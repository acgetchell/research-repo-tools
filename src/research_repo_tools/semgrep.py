"""Fixture-specific Semgrep configuration and fail-closed finding checks."""

import re
import tempfile
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from importlib.resources import as_file, files
from pathlib import Path
from types import MappingProxyType
from typing import Any, assert_never, cast, override

import yaml

from research_repo_tools import semgrep_tool
from research_repo_tools.config import Config
from research_repo_tools.process import run_safe_command
from research_repo_tools.semgrep_docs import FENCE, RustBlock, _documentation, documentation_blocks
from research_repo_tools.semgrep_findings import _expected_findings, _finding_mismatches, parse_results
from research_repo_tools.semgrep_policy import extraction_selected, representation_rules

ANNOTATION = re.compile(r"(?<![A-Za-z0-9_])(?P<kind>ruleid|ok):\s*(?P<ids>[A-Za-z0-9_.-]+(?:\s*,\s*[A-Za-z0-9_.-]+)*)")


class _RuleLoader(yaml.SafeLoader):
    """Semgrep configuration mappings must not silently overwrite duplicate keys."""

    @override
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        mapping = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, (str, bool, int, float)):
                raise ValueError("Semgrep YAML mapping keys must be scalar")
            if key in mapping:
                raise ValueError(f"duplicate Semgrep YAML key: {key!r}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def annotations(text: str, namespace: str | tuple[str, ...] = "") -> tuple[tuple[str, str], ...]:
    """Extract fixture expectation kinds and rule IDs matching the selected namespace prefix."""
    return tuple(
        (cast(str, match["kind"]), cast(str, name).strip())
        for match in ANNOTATION.finditer(text)
        for name in match["ids"].split(",")
        if name.strip().startswith(namespace)
    )


def fixtures(path: Path) -> list[Path]:
    """List source fixtures in path order and exclude expected autofix output files."""
    if not path.exists():
        raise ValueError(f"Semgrep fixtures not found: {path}")
    candidates = [path] if path.is_file() else path.rglob("*")
    return sorted(
        (item for item in candidates if item.is_file() and not item.name.endswith(".fixed") and ".fixed." not in item.name), key=lambda item: item.as_posix()
    )


def rules(path: Path) -> dict[str, dict[str, Any]]:
    """Read the Semgrep rule configuration and require distinct nonempty IDs."""
    try:
        parsed = yaml.load(path.read_text(encoding="utf-8"), Loader=_RuleLoader)
    except (yaml.YAMLError, UnicodeError, ValueError) as error:
        raise ValueError(f"{path}: invalid Semgrep configuration: {error}") from error
    if not isinstance(parsed, dict) or not isinstance(parsed.get("rules"), list) or not parsed["rules"]:
        raise ValueError(f"{path}: Semgrep config must contain a rules array")
    result: dict[str, dict[str, Any]] = {}
    for rule in parsed["rules"]:
        if not isinstance(rule, dict) or not isinstance(rule.get("id"), str) or not rule["id"]:
            raise ValueError(f"{path}: every rule requires a nonempty ID")
        if rule["id"] in result:
            raise ValueError(f"{path}: duplicate rule ID: {rule['id']}")
        representation_rules(rule)
        result[rule["id"]] = rule
    return result


def configured_rules(config: Config) -> dict[str, dict[str, Any]]:
    """Combine local rules with the explicit selection from the installed distribution."""
    section = config.semgrep
    source = rules(config.path(section.config)) if section.config is not None else {}
    if section.shared_rules:
        with as_file(files("research_repo_tools").joinpath("rules", "github-actions.yaml")) as catalog:
            shared = rules(catalog)
        for name in section.shared_rules:
            if name not in shared:
                raise ValueError(f"unknown Semgrep shared rule: {name}")
            if name in source:
                raise ValueError(f"local and shared Semgrep rules have the same ID: {name}")
            source[name] = shared[name]
    return source


def fixture_rule_ids(path: Path, source: dict[str, dict[str, Any]], namespace: str | tuple[str, ...] = "") -> list[str]:
    """Return referenced rule IDs in first-occurrence order and reject unknown IDs."""
    annotated = annotations(path.read_text(encoding="utf-8"), namespace)
    names = list(dict.fromkeys(name for _, name in annotated))
    if not names:
        raise ValueError(f"fixture has no Semgrep annotations in namespace {namespace!r}: {path}")
    missing = set(names) - source.keys()
    if missing:
        raise ValueError(f"{path}: unknown annotated rules: {', '.join(sorted(missing))}")
    return names


def build_fixture_config(path: Path, configuration: Path, *, namespace: str = "") -> str:
    """Build a minimal standalone config without relying on YAML indentation."""
    source = rules(configuration)
    return cast(str, yaml.safe_dump({"rules": [source[name] for name in fixture_rule_ids(path, source, namespace)]}, sort_keys=False))


@dataclass(frozen=True, slots=True)
class _SpanCase:
    source: Path
    names: tuple[str, ...]
    expected: Mapping[tuple[str, int], int]
    block: RustBlock | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "names", tuple(self.names))
        object.__setattr__(self, "expected", MappingProxyType(dict(self.expected)))

    @property
    def label(self) -> str:
        if self.block is None:
            return str(self.source)
        return f"{self.source} (Rust block {self.block.index + 1}, lines {self.block.start_line}-{self.block.end_line})"


@dataclass(frozen=True, slots=True)
class _CountCase:
    source: Path
    expected: Mapping[str, int]

    def __post_init__(self) -> None:
        object.__setattr__(self, "expected", MappingProxyType(dict(self.expected)))

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self.expected)

    @property
    def block(self) -> None:
        return None

    @property
    def label(self) -> str:
        return str(self.source)


type _FixtureCase = _SpanCase | _CountCase


@dataclass(slots=True)
class _AnnotationGroup:
    block: RustBlock | None
    names: list[str] = field(default_factory=list)
    expected: Counter[tuple[str, int]] = field(default_factory=Counter)


def _documentation_cases(path: Path, source: dict[str, dict[str, Any]], namespace: str | tuple[str, ...], *, extract: bool = True) -> list[_SpanCase]:
    blocks = documentation_blocks(path) if extract and path.suffix in {".rs", ".md"} else ()
    policies = {name: representation_rules(rule) for name, rule in source.items()}
    lines = _documentation(path, preserve_source=True)
    cases: dict[int | None, _AnnotationGroup] = {}
    for number, line in enumerate(lines, start=1):
        for kind, name in annotations(line, namespace):
            if name not in source:
                raise ValueError(f"{path}: unknown annotated rule: {name}")
            target = number + 1
            while target <= len(lines) and (not lines[target - 1].strip() or FENCE.match(lines[target - 1])):
                target += 1
            block = next((block for block in blocks if block.start_line <= target <= block.end_line), None) if "rust-block" in policies[name] else None
            if block is None and "source" not in policies[name]:
                raise ValueError(f"{path}:{number}: {name} annotation requires a selected Rust block")
            key = None if block is None else block.index
            case = cases.setdefault(key, _AnnotationGroup(block))
            if name not in case.names:
                case.names.append(name)
            if kind == "ruleid":
                case.expected[name, target] += 1
    for block in blocks:
        if block.index not in cases:
            raise ValueError(f"{path} (Rust block {block.index + 1}): fixture block requires Rust-rule annotations")
    if path.suffix == ".rs" and blocks:
        names = list(dict.fromkeys(name for case in cases.values() if case.block is not None for name in case.names))
        native = cases.setdefault(None, _AnnotationGroup(None))
        native.names.extend(name for name in names if name not in native.names and "source" in policies[name])
        if not native.names:
            del cases[None]
    return [_SpanCase(path, tuple(case.names), case.expected, case.block) for case in cases.values()]


def check(config: Config, *, rust_docs: bool = False) -> int:
    """Verify configured scanner rules against source annotations or explicit fixture counts."""
    section = config.semgrep
    if rust_docs and section.counts:
        raise ValueError("documentation fixtures use source annotations; keep count-based fixtures in a separate fixture gate")
    if (section.config is None and not section.shared_rules) or (section.config is not None and section.fixtures is None):
        raise ValueError("semgrep.config and semgrep.fixtures must be explicit")
    source = configured_rules(config)
    paths = fixtures(config.path(section.fixtures)) if section.fixtures is not None else []
    counts = section.counts
    missing_paths = counts.keys() - {path.resolve() for path in paths}
    if missing_paths:
        raise ValueError(f"Semgrep count expectations reference missing fixtures: {', '.join(map(str, sorted(missing_paths)))}")
    namespace = (section.namespace, "rrt.github-actions.") if section.shared_rules else section.namespace
    selected_rules = {name for name in source.keys() - section.shared_rules if name.startswith(section.namespace)}
    if section.config is not None and not selected_rules:
        raise ValueError(f"Semgrep configuration has no rules in namespace {section.namespace!r}")
    positives: set[str] = set()
    selected: list[_FixtureCase] = []
    for path in paths:
        if rust_docs and path.is_symlink():
            raise ValueError(f"fixture symlinks are unsupported: {path}")
        annotated = annotations(path.read_text(encoding="utf-8"), namespace)
        positives.update(name for kind, name in annotated if kind == "ruleid")
        expected_counts = counts.get(path.resolve(), {})
        if not annotated and not expected_counts:
            raise ValueError(f"fixture has no Semgrep annotations or configured count expectations: {path}")
        if annotated:
            if rust_docs:
                selected.extend(
                    _documentation_cases(
                        path,
                        source,
                        namespace,
                        extract=extraction_selected(
                            path.relative_to(config.root).as_posix() if path.is_relative_to(config.root) else path.as_posix(),
                            section.rustdoc_include,
                            section.rustdoc_exclude,
                        ),
                    )
                )
            else:
                names = fixture_rule_ids(path, source, namespace)
                if any("source" not in representation_rules(source[name]) for name in names):
                    raise ValueError(f"{path}: Rust-block annotations require --rust-docs and selected extraction scope")
                expected = {finding: count for finding, count in _expected_findings(path).items() if finding[0].startswith(namespace)}
                selected.append(_SpanCase(path, tuple(names), expected))
        if expected_counts:
            names = [name for name in expected_counts if name.startswith(namespace)]
            if set(names) - source.keys():
                raise ValueError(f"{path}: unknown rules in count expectations")
            if names:
                if any("source" not in representation_rules(source[name]) for name in names):
                    raise ValueError(f"{path}: count expectations require source rules")
                selected.append(_CountCase(path, {name: expected_counts[name] for name in names}))
                positives.update(name for name in names if expected_counts[name] > 0)
    missing = selected_rules - positives
    if missing:
        raise ValueError(f"Semgrep rules without positive fixtures: {', '.join(sorted(missing))}")
    binary = semgrep_tool.verify(config.root).path
    invocation = semgrep_tool.command(binary)
    with tempfile.TemporaryDirectory(prefix="research-repo-semgrep-") as directory:
        temporary = Path(directory)
        shared_fixture = temporary / "github-actions.fixture.yml"
        if section.shared_rules:
            shared_fixture.write_bytes(files("research_repo_tools").joinpath("rules", shared_fixture.name).read_bytes())
            expected = {key: count for key, count in _expected_findings(shared_fixture).items() if key[0] in section.shared_rules}
            missing = set(section.shared_rules) - {name for name, _ in expected}
            if missing:
                raise ValueError(f"Semgrep shared rules without positive fixtures: {', '.join(sorted(missing))}")
            selected.append(_SpanCase(shared_fixture, section.shared_rules, expected))
        for index, case in enumerate(selected):
            path, names = case.source, case.names
            cwd = temporary if path == shared_fixture else config.path(section.cwd)
            count_mode = isinstance(case, _CountCase)
            if case.block is not None:
                path = temporary / "blocks" / str(index) / path.name
                path.parent.mkdir(parents=True)
                path.write_text(case.block.code, encoding="utf-8", newline="\n")
            generated = temporary / str(index) / path.with_suffix(".yaml").name
            generated.parent.mkdir(parents=True)
            case_rules = [representation_rules(source[name])["rust-block" if case.block is not None else "source"] for name in names]
            generated.write_text(yaml.safe_dump({"rules": case_rules}, sort_keys=False), encoding="utf-8", newline="\n")
            # Semgrep's fixture test mode ignores production path filters.
            # Apply that same rule to the span-aware scan: several production
            # rules intentionally exclude tests/semgrep while testing their
            # match logic there. Keep the original fixture filename/location.
            scan_config = generated.with_name("scan.yaml")
            scan_config.write_text(
                yaml.safe_dump(
                    {"rules": [rule if count_mode else {key: value for key, value in rule.items() if key != "paths"} for rule in case_rules]},
                    sort_keys=False,
                ),
                encoding="utf-8",
                newline="\n",
            )
            env = semgrep_tool._scanner_environment(binary, generated.parent)
            target = str(path.relative_to(cwd)) if path.is_relative_to(cwd) else str(path)
            # Scan original fixture paths so filename/directory rules retain meaning.
            result = run_safe_command(
                invocation[0],
                [
                    *invocation[1:],
                    "scan",
                    "--disable-version-check",
                    "--metrics",
                    "off",
                    "--json",
                    "--quiet",
                    "--strict",
                    "--no-rewrite-rule-ids",
                    "--config",
                    str(scan_config),
                    *(["--scan-unknown-extensions"] if case.block is not None else []),
                    target,
                ],
                cwd=cwd,
                env=env,
                timeout=section.timeout,
            )
            try:
                parsed = parse_results(result.stdout)
            except ValueError as error:
                raise ValueError(f"{case.label}: {error}") from error
            actual = parsed.results
            if case.block is not None:
                offset = case.block.start_line - 1
                actual = tuple(replace(finding, start_line=finding.start_line + offset, end_line=finding.end_line + offset) for finding in actual)
            if rust_docs and case.block is None:
                owned = [other for other in selected if other.source == case.source and other.block is not None]
                actual = tuple(
                    finding
                    for finding in actual
                    if not any(
                        finding.check_id in other.names
                        and other.block is not None
                        and other.block.start_line <= finding.start_line <= finding.end_line <= other.block.end_line
                        for other in owned
                    )
                )
            for finding in parsed.results:
                reported_path = finding.path
                if (cwd / reported_path).resolve() != path.resolve():
                    raise ValueError(f"{case.label}: Semgrep finding path does not identify the selected fixture: {reported_path!r}")
            unexpected = {finding.check_id for finding in actual} - set(names)
            if unexpected:
                raise ValueError(f"{case.label}: unexpected Semgrep rules: {', '.join(sorted(unexpected))}")
            match case:
                case _CountCase():
                    found = Counter(finding.check_id for finding in actual)
                    mismatches = tuple(
                        f"{name}: expected {expected} findings, got {found[name]}" for name, expected in case.expected.items() if found[name] != expected
                    )
                case _SpanCase():
                    mismatches = _finding_mismatches(Counter(case.expected), actual)
                case _:
                    assert_never(case)
            if mismatches:
                raise ValueError(f"{case.label}: " + "; ".join(mismatches))
            # Native test mode also verifies autofix output when a companion exists.
            fixed_paths = (Path(str(path) + ".fixed"), path.with_name(f"{path.stem}.fixed{path.suffix}"))
            if not count_mode and any(fixed.exists() for fixed in fixed_paths):
                run_safe_command(
                    invocation[0],
                    [*invocation[1:], "scan", "--disable-version-check", "--metrics", "off", "--test", "--strict", "--config", str(generated), target],
                    cwd=cwd,
                    env=env,
                    timeout=section.timeout,
                )
    return 0
