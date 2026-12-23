"""Parse checkout-independent TOML into immutable, typed settings."""

import re
import stat
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast

from research_repo_tools._parsed_values import positive_integer, typed_entries
from research_repo_tools._parsed_values import table as _table
from research_repo_tools.paper_pdf import PdfPolicy
from research_repo_tools.release_policy import ReleasePolicy as ReleasePolicy
from research_repo_tools.release_policy import ReleaseRule, _parse_rule_replacement, dependency_names
from research_repo_tools.release_publishing import PublishingSettings, parse_publishing
from research_repo_tools.sarif import SarifPolicy

__all__ = ["load", "parse"]

FIELDS = {
    "papers": {"documents"},
    "text": {"line-limit", "include", "exclude"},
    "notebooks": {"advice", "group", "cwd", "id-pattern", "lab", "output-dir", "timeout", "outputs", "prohibit-installs", "reset"},
    "toolchain": {
        "binaries",
        "cargo",
        "inherit-python",
        "inherit-python-tools",
        "inherit-rust",
        "inherit-rust-msrv",
        "rust-msrv-projects",
        "supplier-workflows",
    },
    "deps": {"pyproject", "python-projects", "justfile", "tools", "tool-owners", "uv"},
    "sarif": {"category-prefix", "drivers"},
    "semgrep": {
        "batch-size",
        "config",
        "fixtures",
        "failure-reports",
        "inline-suppressions",
        "jobs",
        "namespace",
        "report-category",
        "report-layout",
        "rustdoc-exclude",
        "rustdoc-include",
        "shared-rules",
        "target-timeout",
        "timeout",
        "cwd",
        "counts",
    },
    "release": {"date-policy", "final-changelog", "required-files", "exclude", "rules", "tag-policy", "published-dependencies"},
    "changelog": {"formatter", "cliff-config", "owner", "repository", "dependency-bodies", "date-source", "citation", "published-history"},
    "publishing": {
        "expected-title",
        "generated-notes",
        "package",
        "registry",
        "repository",
        "require-immutable",
        "required-assets",
        "required-checks",
        "reuse",
    },
    "zizmor": {"persona", "timeout"},
}


@dataclass(frozen=True, slots=True)
class TextSettings:
    """File-selection patterns and an optional line-length limit for consumer text checks."""

    line_limit: int | None = None
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.line_limit is not None:
            positive_integer(self.line_limit, "text.line-limit")
        for name in ("include", "exclude"):
            object.__setattr__(self, name, _path_entries(getattr(self, name), f"text.{name}"))


@dataclass(frozen=True, slots=True)
class PaperDocument:
    """A TeX source paired with its PDF, expected identity, and inspection policy."""

    tex: str
    pdf: str
    identity: str
    policy: PdfPolicy = field(default_factory=PdfPolicy)
    reference: str | None = None

    def __post_init__(self) -> None:
        for name in ("tex", "pdf", "identity"):
            _string(getattr(self, name), f"paper {name}")
        if self.reference is not None:
            _string(self.reference, "paper reference")
        if not isinstance(self.policy, PdfPolicy):
            raise TypeError("paper policy must be a PdfPolicy")


@dataclass(frozen=True, slots=True)
class NotebookAdvice:
    """Consumer settings for advisory notebook checks and their severity."""

    descriptive_ids: bool = True
    ruff_rules: tuple[str, ...] = ()
    strict: bool = False
    subprocess_timeout: bool = False

    def __post_init__(self) -> None:
        for name in ("descriptive_ids", "strict", "subprocess_timeout"):
            _boolean(getattr(self, name), f"notebooks.advice.{name.replace('_', '-')}")
        object.__setattr__(self, "ruff_rules", _notebook_rules(self.ruff_rules))


@dataclass(frozen=True, slots=True)
class NotebookLab:
    """Browser and scratch-directory settings for launching JupyterLab."""

    browser: bool = False
    scratch_dir: str = "target/jupyter"

    def __post_init__(self) -> None:
        _boolean(self.browser, "notebooks.lab.browser")
        _string(self.scratch_dir, "notebooks.lab.scratch-dir")


@dataclass(frozen=True, slots=True)
class NotebookReset:
    """Selections for source notebooks, scratch files, and checkpoints during reset."""

    sources: tuple[str, ...] = ()
    scratch: tuple[str, ...] = ()
    checkpoints: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("sources", "scratch", "checkpoints"):
            object.__setattr__(self, name, _notebook_paths(getattr(self, name), name))


def notebook_id_pattern(value: object) -> re.Pattern[str] | None:
    """Compile an opt-in full-match policy; nbformat validity remains separate."""
    if value is None:
        return None
    pattern = _string(value, "notebooks.id-pattern")
    try:
        return re.compile(pattern)
    except (re.PatternError, OverflowError, RecursionError) as error:
        raise ValueError(f"notebooks.id-pattern must be a valid regular expression: {error}") from error


def notebook_output_policy(value: object) -> Literal["clear", "preserve"]:
    """Parse the output policy used by configuration and direct notebook checks."""
    if value == "clear":
        return "clear"
    if value == "preserve":
        return "preserve"
    raise ValueError("notebooks.outputs must be clear or preserve")


@dataclass(frozen=True, slots=True)
class NotebookSettings:
    """Consumer defaults for the notebook environment, execution, output handling, and analysis."""

    group: str = "notebook"
    cwd: str = "."
    output_dir: str = "target/notebooks"
    timeout: int = 600
    outputs: Literal["clear", "preserve"] = "clear"
    advice: NotebookAdvice = field(default_factory=NotebookAdvice)
    prohibit_installs: bool = False
    id_pattern: str | None = None
    lab: NotebookLab = field(default_factory=NotebookLab)
    reset: NotebookReset = field(default_factory=NotebookReset)

    def __post_init__(self) -> None:
        _string(self.group, "notebooks.group")
        _string(self.cwd, "notebooks.cwd")
        _string(self.output_dir, "notebooks.output-dir")
        positive_integer(self.timeout, "notebooks.timeout")
        object.__setattr__(self, "outputs", notebook_output_policy(self.outputs))
        _boolean(self.prohibit_installs, "notebooks.prohibit-installs")
        notebook_id_pattern(self.id_pattern)
        for name, expected in (("advice", NotebookAdvice), ("lab", NotebookLab), ("reset", NotebookReset)):
            if not isinstance(getattr(self, name), expected):
                raise ValueError(f"notebooks.{name} must be {expected.__name__}")


@dataclass(frozen=True, slots=True)
class SupplierWorkflow:
    """A single checkout-free uvx job or a call to a named RRT reusable workflow."""

    path: str
    job: str
    reusable: str | None = None

    def __post_init__(self) -> None:
        from research_repo_tools.release_policy import relative_path

        relative_path(self.path)
        if not re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", self.path) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", _string(self.job, "job")):
            raise ValueError("supplier-workflows requires an exact .github/workflows file and job ID")
        if self.reusable is not None and not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.ya?ml", _string(self.reusable, "reusable")):
            raise ValueError("supplier-workflows.reusable requires an RRT workflow filename")


def _supplier_workflows(value: object) -> tuple[SupplierWorkflow, ...]:
    result = []
    for entry in typed_entries(value, dict, "toolchain.supplier-workflows"):
        if set(entry) == {"path", "job", "runner"} and entry["runner"] == "uvx":
            reusable = None
        elif set(entry) == {"path", "job", "reusable"}:
            reusable = _string(entry["reusable"], "supplier-workflows.reusable")
        else:
            raise ValueError('supplier-workflows requires path, job and either runner = "uvx" or reusable')
        result.append(SupplierWorkflow(_string(entry["path"], "supplier-workflows.path"), _string(entry["job"], "supplier-workflows.job"), reusable))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class ToolchainSettings:
    """Managed tool declarations and the Python settings inherited from the shared package."""

    cargo: Mapping[str, str] = field(default_factory=dict)
    inherit_python: bool = False
    binaries: Mapping[str, str] = field(default_factory=dict)
    inherit_python_tools: bool = False
    inherit_rust: bool = False
    inherit_rust_msrv: bool = False
    rust_msrv_projects: tuple[str, ...] = ()
    supplier_workflows: tuple[SupplierWorkflow, ...] = ()

    def __post_init__(self) -> None:
        from research_repo_tools.files import require_distinct_paths

        workflows = typed_entries(self.supplier_workflows, SupplierWorkflow, "toolchain.supplier-workflows")
        require_distinct_paths(tuple(dict.fromkeys(item.path for item in workflows)), "supplier-workflows")
        if len({(item.path, item.job.casefold()) for item in workflows}) != len(workflows):
            raise ValueError("duplicate or conflicting supplier-workflows job")
        object.__setattr__(self, "supplier_workflows", workflows)
        _boolean(self.inherit_rust, "toolchain.inherit-rust")
        _boolean(self.inherit_rust_msrv, "toolchain.inherit-rust-msrv")
        if self.inherit_rust_msrv and not self.inherit_rust:
            raise ValueError("inherit-rust-msrv requires inherit-rust")
        projects = typed_entries(self.rust_msrv_projects, str, "toolchain.rust-msrv-projects")
        if projects and not self.inherit_rust_msrv:
            raise ValueError("rust-msrv-projects requires inherit-rust-msrv")
        if len(set(projects)) != len(projects) or any(not name.strip() for name in projects):
            raise ValueError("rust-msrv-projects requires distinct, nonempty project names")
        object.__setattr__(self, "rust_msrv_projects", projects)
        _boolean(self.inherit_python, "toolchain.inherit-python")
        _boolean(self.inherit_python_tools, "toolchain.inherit-python-tools")
        for name in ("cargo", "binaries"):
            pins = _strings(dict(getattr(self, name)), f"toolchain.{name}")
            object.__setattr__(self, name, MappingProxyType(pins))


@dataclass(frozen=True, slots=True)
class DependencySettings:
    """Consumer manifests, Just pins, and tool owners used by the dependency update commands."""

    pyproject: str = "pyproject.toml"
    justfile: str = "justfile"
    tools: Mapping[str, str] = field(default_factory=dict)
    uv: str = "uv"
    tool_owners: Mapping[str, str] = field(default_factory=dict)
    python_projects: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("pyproject", "justfile", "uv"):
            _string(getattr(self, name), f"deps.{name}")
        object.__setattr__(self, "tools", MappingProxyType(_strings(dict(self.tools), "deps.tools")))
        object.__setattr__(self, "tool_owners", MappingProxyType(_strings(dict(self.tool_owners), "deps.tool-owners")))
        object.__setattr__(self, "python_projects", _path_entries(self.python_projects, "deps.python-projects"))
        if any(owner not in {"cargo", "homebrew"} for owner in self.tool_owners.values()):
            raise ValueError("deps.tool-owners supports cargo and homebrew; migrate prebuilt tools to toolchain.binaries")
        if self.tool_owners.keys() - set(self.tools.values()) or "uv" in self.tool_owners:
            raise ValueError("deps.tool-owners must name mapped tools other than uv (uv ownership is detected)")
        if "just" in self.tool_owners:
            raise ValueError("Just is supplied by the shared rust-just dependency; remove its competing Just variable and ownership declaration")


@dataclass(frozen=True, slots=True)
class SemgrepSettings:
    """Scanner inputs, fixture expectations, execution limits, and report settings for a consumer."""

    config: str | None = None
    fixtures: str | None = None
    namespace: str = ""
    timeout: int = 300
    cwd: str = "."
    counts: Mapping[Path, Mapping[str, int]] = field(default_factory=dict)
    batch_size: int = 100
    inline_suppressions: bool = False
    jobs: int = 1
    report_category: str = "semgrep"
    report_layout: Literal["aggregate", "numbered"] = "aggregate"
    target_timeout: int = 120
    failure_reports: Literal["clear", "retain"] = "clear"
    rustdoc_include: tuple[str, ...] = ("**",)
    rustdoc_exclude: tuple[str, ...] = ()
    shared_rules: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("batch_size", "jobs", "target_timeout", "timeout"):
            positive_integer(getattr(self, name), f"semgrep.{name.replace('_', '-')}")
        _boolean(self.inline_suppressions, "semgrep.inline-suppressions")
        if self.report_layout not in ("aggregate", "numbered"):
            raise ValueError("semgrep.report-layout must be aggregate or numbered")
        if self.failure_reports not in ("clear", "retain"):
            raise ValueError("semgrep.failure-reports must be clear or retain")
        for name in ("rustdoc_include", "rustdoc_exclude"):
            value = getattr(self, name)
            if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) or not item or "\0" in item for item in value):
                raise ValueError(f"semgrep.{name.replace('_', '-')} must be an array of nonempty glob strings")
            object.__setattr__(self, name, tuple(value))
        if not isinstance(self.report_category, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", self.report_category) is None:
            raise ValueError("semgrep.report-category must be a filename-safe identifier")
        object.__setattr__(self, "counts", _fixture_counts(self.counts))
        if not isinstance(self.shared_rules, (list, tuple)):
            raise ValueError("semgrep.shared-rules must be an array of rule IDs")
        shared = tuple(_string(name, "semgrep.shared-rules") for name in self.shared_rules)
        if len(shared) != len(set(shared)):
            raise ValueError("duplicate rule ID in semgrep.shared-rules")
        object.__setattr__(self, "shared_rules", shared)


@dataclass(frozen=True, slots=True)
class ChangelogSettings:
    """Sources and formatting policy for generating the consumer's changelog."""

    formatter: str | None = None
    cliff_config: str | None = None
    owner: str | None = None
    repository: str | None = None
    dependency_bodies: Literal["concise", "preserve"] = "concise"
    date_source: Literal["explicit", "citation"] = "explicit"
    citation: str = "CITATION.cff"
    published_history: str | None = None

    def __post_init__(self) -> None:
        if self.published_history is not None and not re.fullmatch(r"[0-9a-f]{40}", self.published_history):
            raise ValueError("changelog.published-history requires a full reviewed Git commit SHA")
        if self.date_source not in ("explicit", "citation"):
            raise ValueError("changelog.date-source must be explicit or citation")
        from research_repo_tools.release_policy import relative_path

        relative_path(self.citation)
        if not isinstance(self.dependency_bodies, str) or self.dependency_bodies not in {"concise", "preserve"}:
            raise ValueError("changelog.dependency-bodies must be concise or preserve")
        if self.cliff_config is not None and self.dependency_bodies != "concise":
            raise ValueError("changelog.dependency-bodies requires the shared template; remove cliff-config")


@dataclass(frozen=True, slots=True)
class ZizmorSettings:
    """Scanner persona and time budget in seconds for workflow audits."""

    persona: Literal["regular", "pedantic", "auditor"] | None = None
    timeout: int = 300

    def __post_init__(self) -> None:
        if self.persona is not None and self.persona not in ("regular", "pedantic", "auditor"):
            raise ValueError("zizmor.persona must be regular, pedantic, or auditor")
        positive_integer(self.timeout, "zizmor.timeout")


@dataclass(frozen=True, slots=True)
class Config:
    """Parsed consumer settings with a root for interpreting relative paths."""

    root: Path
    toolchain: ToolchainSettings = field(default_factory=ToolchainSettings)
    deps: DependencySettings = field(default_factory=DependencySettings)
    semgrep: SemgrepSettings = field(default_factory=SemgrepSettings)
    release: ReleasePolicy = field(default_factory=ReleasePolicy)
    changelog: ChangelogSettings = field(default_factory=ChangelogSettings)
    notebooks: NotebookSettings = field(default_factory=NotebookSettings)
    zizmor: ZizmorSettings = field(default_factory=ZizmorSettings)
    publishing: PublishingSettings | None = None
    sarif: SarifPolicy | None = None
    text: TextSettings = field(default_factory=TextSettings)
    papers: Mapping[str, PaperDocument] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "papers", MappingProxyType(dict(self.papers)))

    def path(self, value: str | Path) -> Path:
        """Interpret relative paths under the consumer root and preserve absolute paths."""
        return self.root / value

    def executable(self, value: str) -> str:
        """Resolve explicit executable paths at the consumer root; keep PATH names."""
        return str(self.path(value)) if "/" in value or "\\" in value else value


def _section(data: dict[str, object], name: str) -> dict[str, object]:
    value = _table(data.get(name, {}), name)
    if value.keys() - FIELDS[name]:
        raise ValueError(f"invalid or unknown fields in {name} configuration")
    return value


def _string(value: object, context: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"invalid value for {context}: {value!r}; expected a nonempty string")
    return value


def _boolean(value: object, context: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{context} must be a boolean")
    return value


def _report_layout(value: object) -> Literal["aggregate", "numbered"]:
    if value == "aggregate":
        return "aggregate"
    if value == "numbered":
        return "numbered"
    raise ValueError("semgrep.report-layout must be aggregate or numbered")


def _sarif_policy(section: dict[str, object]) -> SarifPolicy:
    drivers = {}
    for name, prefixes in _table(section.get("drivers"), "sarif.drivers").items():
        if not isinstance(prefixes, list):
            raise ValueError("sarif driver namespaces must be arrays")
        drivers[name] = tuple(_string(prefix, "sarif namespace") for prefix in prefixes)
    return SarifPolicy(drivers, _string(section.get("category-prefix", "analysis"), "sarif.category-prefix"))


def _optional_string(section: dict[str, object], key: str, context: str) -> str | None:
    return _string(section[key], f"{context}.{key}") if key in section else None


def _strings(value: object, context: str) -> dict[str, str]:
    return {_string(key, context): _string(item, f"{context}.{key}") for key, item in _table(value, context).items()}


def _fixture_counts(value: object) -> Mapping[Path, Mapping[str, int]]:
    if not isinstance(value, Mapping):
        raise ValueError("semgrep.counts must map fixture paths to rule counts")
    parsed: dict[Path, Mapping[str, int]] = {}
    for path, counts in value.items():
        if not isinstance(path, Path):
            raise ValueError("semgrep.counts must map fixture paths to rule counts")
        parsed[path] = _rule_counts(counts, str(path))
    return MappingProxyType(parsed)


def _rule_counts(value: object, path: str) -> Mapping[str, int]:
    if not isinstance(value, Mapping) or not value:
        raise ValueError(f"semgrep.counts.{path} must contain rule counts")
    parsed: dict[str, int] = {}
    for rule, count in value.items():
        rule = _string(rule, "semgrep.counts rule")
        if type(count) is not int or count < 0:
            raise ValueError(f"semgrep.counts.{path}.{rule} must be a nonnegative integer")
        parsed[rule] = count
    return MappingProxyType(parsed)


def _counts(value: object, root: Path) -> dict[Path, Mapping[str, int]]:
    result: dict[Path, Mapping[str, int]] = {}
    for raw_path, raw_counts in _table(value, "semgrep.counts").items():
        path = (root / _string(raw_path, "semgrep.counts path")).resolve()
        if path in result:
            raise ValueError(f"duplicate semgrep.counts fixture path: {raw_path!r} resolves to {path}")
        result[path] = _rule_counts(raw_counts, raw_path)
    return result


def _release_paths(value: object, context: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError(f"{context} must be an array of paths")
    return _path_entries(value, context)


def _path_entries(value: object, context: str) -> tuple[str, ...]:
    """Capture individual configuration paths from a TOML array or a settings constructor."""
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{context} must be a sequence of paths")
    return tuple(_string(item, context) for item in value)


def _release_rules(value: object) -> tuple[ReleaseRule, ...]:
    if not isinstance(value, list):
        raise ValueError("release.rules must be an array of tables")
    rules = []
    for item in value:
        rule = _table(item, "release rule")
        if rule.keys() - {"path", "pattern", "value", "source", "count", "exclude"}:
            raise ValueError("unknown release rule field")
        source = rule.get("source")
        if source not in (None, "version", "tag", "previous-tag", "release-date"):
            raise ValueError("invalid release rule source")
        count = rule.get("count", 1)
        if type(count) is not int:
            raise ValueError("release rule count must be a positive integer")
        rules.append(
            ReleaseRule(
                path=_string(rule.get("path"), "release rule path"),
                pattern=_string(rule.get("pattern"), "release rule pattern"),
                replacement=_parse_rule_replacement(_optional_string(rule, "value", "release rule"), source),
                count=count,
                exclude=_optional_string(rule, "exclude", "release rule"),
            )
        )
    return tuple(rules)


def _notebook_rules(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("notebooks.advice.ruff-rules must be an array of Ruff rule codes or prefixes")
    parsed: list[str] = []
    for rule in value:
        if not isinstance(rule, str) or re.fullmatch(r"[A-Z]+[0-9]*", rule) is None:
            raise ValueError("notebooks.advice.ruff-rules must be an array of Ruff rule codes or prefixes")
        parsed.append(rule)
    if len(set(parsed)) != len(parsed):
        raise ValueError("notebooks.advice.ruff-rules must be distinct")
    return tuple(parsed)


def _notebook_advice(value: object) -> NotebookAdvice:
    section = _table(value, "notebooks.advice")
    if section.keys() - {"descriptive-ids", "ruff-rules", "strict", "subprocess-timeout"}:
        raise ValueError("unknown notebooks.advice field")
    return NotebookAdvice(
        descriptive_ids=_boolean(section.get("descriptive-ids", True), "notebooks.advice.descriptive-ids"),
        ruff_rules=_notebook_rules(section.get("ruff-rules", [])),
        strict=_boolean(section.get("strict", False), "notebooks.advice.strict"),
        subprocess_timeout=_boolean(section.get("subprocess-timeout", False), "notebooks.advice.subprocess-timeout"),
    )


def _notebook_lab(value: object) -> NotebookLab:
    section = _table(value, "notebooks.lab")
    if section.keys() - {"browser", "scratch-dir"}:
        raise ValueError("unknown notebooks.lab field")
    return NotebookLab(
        browser=_boolean(section.get("browser", False), "notebooks.lab.browser"),
        scratch_dir=_string(section.get("scratch-dir", "target/jupyter"), "notebooks.lab.scratch-dir"),
    )


def _notebook_paths(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"notebooks.reset.{key} must be an array of nonempty literal paths without NUL")
    parsed: list[str] = []
    for path in value:
        if not isinstance(path, str) or not path or "\0" in path:
            raise ValueError(f"notebooks.reset.{key} must be an array of nonempty literal paths without NUL")
        parsed.append(path)
    if len(set(parsed)) != len(parsed):
        raise ValueError(f"notebooks.reset.{key} paths must be distinct")
    return tuple(parsed)


def _notebook_reset(value: object) -> NotebookReset:
    section = _table(value, "notebooks.reset")
    if section.keys() - {"sources", "scratch", "checkpoints"}:
        raise ValueError("unknown notebooks.reset field")
    paths = {key: _notebook_paths(section.get(key, []), key) for key in ("sources", "scratch", "checkpoints")}
    return NotebookReset(**paths)


def _papers(section: dict[str, object]) -> dict[str, PaperDocument]:
    documents = {}
    for name, raw in _table(section.get("documents", {}), "papers.documents").items():
        document = _table(raw, f"papers.documents.{name}")
        if document.keys() - {"tex", "pdf", "identity", "min-pages", "require-text", "forbid-text", "reference"}:
            raise ValueError(f"unknown paper document field: {name}")
        documents[_string(name, "paper name")] = PaperDocument(
            tex=_string(document.get("tex"), "paper tex"),
            pdf=_string(document.get("pdf"), "paper pdf"),
            identity=_string(document.get("identity"), "paper identity"),
            policy=PdfPolicy(
                positive_integer(document.get("min-pages", 1), "paper min-pages"),
                _release_paths(document.get("require-text", []), "paper require-text"),
                _release_paths(document.get("forbid-text", []), "paper forbid-text"),
            ),
            reference=_optional_string(document, "reference", "paper"),
        )
    return documents


def parse(value: object, *, root: Path) -> Config:
    """Parse a schema-1 configuration table and resolve its consumer root."""
    data = _table(value, "research-repo-tools configuration")
    unknown = data.keys() - {"schema", *FIELDS}
    if unknown:
        raise ValueError(f"unknown configuration keys: {', '.join(sorted(unknown))}")
    if type(data.get("schema", 1)) is not int or data.get("schema", 1) != 1:
        raise ValueError("configuration schema must be integer 1")
    root = root.resolve()
    text = _section(data, "text")
    toolchain = _section(data, "toolchain")
    inherit_python = _boolean(toolchain.get("inherit-python", False), "toolchain.inherit-python")
    inherit_python_tools = _boolean(toolchain.get("inherit-python-tools", False), "toolchain.inherit-python-tools")
    deps = _section(data, "deps")
    mapped = _strings(deps.get("tools", {}), "deps.tools")
    cargo = _strings(toolchain.get("cargo", {}), "toolchain.cargo")
    binaries = _strings(toolchain.get("binaries", {}), "toolchain.binaries")
    if overlap := set(mapped.values()) & (cargo.keys() | binaries.keys()):
        raise ValueError(f"tool ownership is ambiguous between user pins and managed declarations: {', '.join(sorted(overlap))}")
    semgrep = _section(data, "semgrep")
    sarif = _section(data, "sarif")
    release = _section(data, "release")
    changelog = _section(data, "changelog")
    notebooks = _section(data, "notebooks")
    zizmor = _section(data, "zizmor")
    persona = zizmor.get("persona")
    if "persona" in zizmor and persona not in ("regular", "pedantic", "auditor"):
        raise ValueError("zizmor.persona must be regular, pedantic, or auditor")
    zizmor_timeout = positive_integer(zizmor.get("timeout", 300), "zizmor.timeout")
    notebook_timeout = positive_integer(notebooks.get("timeout", 600), "notebooks.timeout")
    notebook_outputs = notebook_output_policy(notebooks.get("outputs", "clear"))
    prohibit_installs = _boolean(notebooks.get("prohibit-installs", False), "notebooks.prohibit-installs")
    timeout = positive_integer(semgrep.get("timeout", 300), "semgrep.timeout")
    raw_policy = release.get("date-policy", "today")
    if raw_policy == "today":
        date_policy: Literal["today", "declared"] = "today"
    elif raw_policy == "declared":
        date_policy = "declared"
    else:
        raise ValueError("release.date-policy must be today or declared")
    final = _boolean(release.get("final-changelog", False), "release.final-changelog")
    return Config(
        root=root,
        text=TextSettings(
            positive_integer(text["line-limit"], "text.line-limit") if "line-limit" in text else None,
            _release_paths(text.get("include", []), "text.include"),
            _release_paths(text.get("exclude", []), "text.exclude"),
        ),
        papers=_papers(_section(data, "papers")),
        zizmor=ZizmorSettings(cast(Literal["regular", "pedantic", "auditor"] | None, persona), zizmor_timeout),
        toolchain=ToolchainSettings(
            cargo=cargo,
            inherit_rust=_boolean(toolchain.get("inherit-rust", False), "toolchain.inherit-rust"),
            inherit_rust_msrv=_boolean(toolchain.get("inherit-rust-msrv", False), "toolchain.inherit-rust-msrv"),
            rust_msrv_projects=typed_entries(toolchain.get("rust-msrv-projects", []), str, "toolchain.rust-msrv-projects"),
            supplier_workflows=_supplier_workflows(toolchain.get("supplier-workflows", [])),
            inherit_python=inherit_python,
            binaries=binaries,
            inherit_python_tools=inherit_python_tools,
        ),
        deps=DependencySettings(
            pyproject=_string(deps.get("pyproject", "pyproject.toml"), "deps.pyproject"),
            justfile=_string(deps.get("justfile", "justfile"), "deps.justfile"),
            tools=mapped,
            uv=_string(deps.get("uv", "uv"), "deps.uv"),
            tool_owners=_strings(deps.get("tool-owners", {}), "deps.tool-owners"),
            python_projects=_release_paths(deps.get("python-projects", []), "deps.python-projects"),
        ),
        semgrep=SemgrepSettings(
            config=_optional_string(semgrep, "config", "semgrep"),
            fixtures=_optional_string(semgrep, "fixtures", "semgrep"),
            namespace=_optional_string(semgrep, "namespace", "semgrep") or "",
            timeout=timeout,
            cwd=_string(semgrep.get("cwd", "."), "semgrep.cwd"),
            counts=_counts(semgrep.get("counts", {}), root),
            batch_size=positive_integer(semgrep.get("batch-size", 100), "semgrep.batch-size"),
            inline_suppressions=_boolean(semgrep.get("inline-suppressions", False), "semgrep.inline-suppressions"),
            jobs=positive_integer(semgrep.get("jobs", 1), "semgrep.jobs"),
            report_category=_string(semgrep.get("report-category", "semgrep"), "semgrep.report-category"),
            report_layout=_report_layout(semgrep.get("report-layout", "aggregate")),
            target_timeout=positive_integer(semgrep.get("target-timeout", 120), "semgrep.target-timeout"),
            failure_reports=cast(Literal["clear", "retain"], semgrep.get("failure-reports", "clear")),
            rustdoc_include=cast(tuple[str, ...], semgrep.get("rustdoc-include", ("**",))),
            rustdoc_exclude=cast(tuple[str, ...], semgrep.get("rustdoc-exclude", ())),
            shared_rules=cast(tuple[str, ...], semgrep.get("shared-rules", ())),
        ),
        sarif=_sarif_policy(sarif) if "sarif" in data else None,
        release=ReleasePolicy(
            date_policy,
            final,
            required_files=_release_paths(release.get("required-files", []), "release.required-files"),
            exclude=_release_paths(release.get("exclude", []), "release.exclude"),
            rules=_release_rules(release.get("rules", [])),
            tag_policy=cast(Literal["normalized-stable", "canonical-stable"], release.get("tag-policy", "normalized-stable")),
            published_dependencies=dependency_names(release.get("published-dependencies", ())),
        ),
        changelog=ChangelogSettings(
            formatter=_optional_string(changelog, "formatter", "changelog"),
            cliff_config=_optional_string(changelog, "cliff-config", "changelog"),
            owner=_optional_string(changelog, "owner", "changelog"),
            repository=_optional_string(changelog, "repository", "changelog"),
            dependency_bodies=cast(Literal["concise", "preserve"], changelog.get("dependency-bodies", "concise")),
            date_source=cast(Literal["explicit", "citation"], changelog.get("date-source", "explicit")),
            published_history=_optional_string(changelog, "published-history", "changelog"),
            citation=_string(changelog.get("citation", "CITATION.cff"), "changelog.citation"),
        ),
        publishing=parse_publishing(_section(data, "publishing")) if "publishing" in data else None,
        notebooks=NotebookSettings(
            group=_string(notebooks.get("group", "notebook"), "notebooks.group"),
            cwd=_string(notebooks.get("cwd", "."), "notebooks.cwd"),
            output_dir=_string(notebooks.get("output-dir", "target/notebooks"), "notebooks.output-dir"),
            timeout=notebook_timeout,
            outputs=notebook_outputs,
            advice=_notebook_advice(notebooks.get("advice", {})),
            prohibit_installs=prohibit_installs,
            id_pattern=_optional_string(notebooks, "id-pattern", "notebooks"),
            lab=_notebook_lab(notebooks.get("lab", {})),
            reset=_notebook_reset(notebooks.get("reset", {})),
        ),
    )


def load(path: Path | None = None, root: Path | None = None) -> Config:
    """Load settings from an explicit file or the consumer pyproject.toml.

    Resolve an explicit relative filename from the working directory. Settings
    use root when supplied and otherwise the configuration file's directory.
    An absent default file yields defaults. An explicit file must exist.
    """
    filename = path or (root or Path.cwd()) / "pyproject.toml"
    try:
        mode = filename.stat().st_mode
    except FileNotFoundError:
        if path is not None or filename.is_symlink():
            raise ValueError(f"configuration not found: {filename}") from None
        return parse({}, root=root or filename.parent)
    if not stat.S_ISREG(mode):
        raise ValueError(f"configuration must be a regular file: {filename}")
    try:
        document = tomllib.loads(filename.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise tomllib.TOMLDecodeError(f"invalid TOML configuration {filename}: {error.msg}", error.doc, error.pos) from error
    except UnicodeError as error:
        raise ValueError(f"invalid TOML configuration {filename}: {error}") from error
    data = _table(document.get("tool", {}), f"{filename}: tool").get("research-repo-tools", {}) if filename.name == "pyproject.toml" else document
    return parse(data, root=root or filename.parent)
