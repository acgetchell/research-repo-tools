"""Byte-preserving document sections, retained timing renderers, and publication plans."""

import html
import os
import posixpath
import re
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from research_repo_tools import git_inspect
from research_repo_tools.criterion import Comparison, ComparisonSet, Unit, _format_estimate, _markdown_text, _unit
from research_repo_tools.evidence import _string, _string_pairs, sha256
from research_repo_tools.files import _glob_paths, _read_if_present, _text_diff, _validate_distinct_paths, replace_many
from research_repo_tools.git_inspect import _OBJECT_ID, _local_tag_exists, _resolve_local_commit
from research_repo_tools.release_policy import FixedValue, ReleaseRule, _relative_path, relative_path
from research_repo_tools.release_tags import STABLE_TAG

__all__ = [
    "GitCheck",
    "GlobCheck",
    "MarkerPair",
    "PublicationPlan",
    "RunSelectionCheck",
    "TableLayout",
    "plan_outputs",
    "plan_publication",
    "preview_publication",
    "publish_publication",
    "render_svg",
    "render_table",
    "replace_section",
    "verify_tagged_files",
]


@dataclass(frozen=True, slots=True)
class MarkerPair:
    """Distinct single-line UTF-8 delimiters occurring exactly once and in order."""

    begin: str
    end: str

    def __post_init__(self) -> None:
        _string(self.begin, "begin marker")
        _string(self.end, "end marker")
        if self.begin in self.end or self.end in self.begin:
            raise ValueError("publication markers must be distinct and must not contain each other")


def replace_section(document: bytes, markers: MarkerPair, content: str) -> bytes:
    """Replace only the bytes between delimiters, inserting two LF on each side.

    Surrounding bytes (including BOM, CRLF, historical links, and non-UTF-8 text)
    are untouched. Content is UTF-8 with LF, without either delimiter. A second
    call with the same content is byte-identical.
    """
    if not isinstance(document, bytes) or not isinstance(content, str):
        raise TypeError("publication requires document bytes and string content")
    begin, end = markers.begin.encode("utf-8"), markers.end.encode("utf-8")
    first, last = document.find(begin), document.find(end)
    if first < 0 or last < 0 or document.find(begin, first + 1) >= 0 or document.find(end, last + 1) >= 0 or first + len(begin) > last:
        raise ValueError("document must contain exactly one ordered publication marker pair")
    if markers.begin in content or markers.end in content:
        raise ValueError("rendered content must not contain publication markers")
    body = content.replace("\r\n", "\n").replace("\r", "\n").strip("\n").encode("utf-8")
    result = document[: first + len(begin)] + b"\n\n" + body + b"\n\n" + document[last:]
    # Delimiters may also straddle the content boundary for non-HTML markers.
    if result.find(begin, result.find(begin) + 1) >= 0 or result.find(end, result.find(end) + 1) >= 0:
        raise ValueError("rendered content creates an ambiguous publication marker")
    return result


@dataclass(frozen=True, slots=True)
class TableLayout:
    """Explicit ordered (benchmark, display label) rows and recorded timing unit.

    Labels do not select rows. Unit must match the evidence; no conversion,
    workload selection, eligibility, or scientific conclusion is inferred.
    """

    rows: tuple[tuple[str, str], ...]
    baseline_label: str
    current_label: str
    unit: Unit

    def __post_init__(self) -> None:
        rows = _string_pairs(self.rows, "benchmark", "row label")
        if not rows or len(dict(rows)) != len(rows):
            raise ValueError("publication requires a nonempty selection of unique benchmarks")
        _string(self.baseline_label, "baseline label")
        _string(self.current_label, "current label")
        _unit(self.unit)
        object.__setattr__(self, "rows", rows)


def _selected(comparison: ComparisonSet, layout: TableLayout) -> tuple[tuple[str, Comparison], ...]:
    if layout.unit != comparison.baseline.unit:
        raise ValueError(f"publication unit {layout.unit} does not match retained unit {comparison.baseline.unit}")
    rows = {row.benchmark: row for row in comparison.comparisons}
    missing = [name for name, _ in layout.rows if name not in rows]
    if missing:
        raise ValueError(f"publication rows must have both baseline and current evidence: {missing}")
    return tuple((label, rows[name]) for name, label in layout.rows)


def render_table(comparison: ComparisonSet, layout: TableLayout) -> str:
    """Render selected retained timings with recorded bounds and coverage counts."""
    selected = _selected(comparison, layout)
    lines = [
        f"Statistic: {comparison.baseline.statistic}. Unit: {layout.unit}.",
        "",
        f"| Benchmark | {_markdown_text(layout.baseline_label)} | {_markdown_text(layout.current_label)} | Baseline/current | Time reduction (%) |",
        "| --- | --- | --- | --- | --- |",
    ]
    for label, row in selected:
        lines.append(
            f"| {_markdown_text(label)} | {_format_estimate(row.baseline, layout.unit)} | {_format_estimate(row.current, layout.unit)} | "
            f"{row.speedup:.6g} | {row.percent_reduction:.6g} |"
        )
    lines.extend(
        [
            "",
            f"Coverage: {len(selected)} selected of {len(comparison.comparisons)} comparable; "
            f"{len(comparison.missing_baseline)} current-only; {len(comparison.missing_current)} baseline-only benchmarks.",
            "",
            "Ratios are point estimates, not significance tests or scientific acceptance.",
        ]
    )
    return "\n".join(lines) + "\n"


def render_svg(comparison: ComparisonSet, layout: TableLayout) -> bytes:
    """Render deterministic accessible SVG bars without plotting dependencies.

    Bar lengths show baseline/current point ratios with a reference at one.
    Labels are XML text, never markup; repeated display labels remain separate
    rows. There are no timestamps, fonts to download, or random identifiers.
    """
    return _render_ratio_svg(
        comparison,
        layout,
        description="Baseline time / current time, point estimates. Greater than one means less current time. No significance test.",
        caption="Baseline/current point ratio; dashed line = 1",
    )


def _render_ratio_svg(comparison: ComparisonSet, layout: TableLayout, *, description: str, caption: str, identity: str | None = None) -> bytes:
    """Shared geometry for comparison and complete-run point-ratio views."""
    rows = _selected(comparison, layout)
    if any("\ufffe" in text or "\uffff" in text for text in (layout.current_label, layout.baseline_label, *(label for label, _ in rows))):
        raise ValueError("SVG labels must be valid XML text")
    label_width = max(200, 9 * max(len(label) for label, _ in rows) + 20)
    title_text = f"{layout.current_label} against {layout.baseline_label}"
    width, height = max(label_width + 490, 9 * len(title_text) + 32), 110 + 32 * len(rows)
    maximum = max(1.0, *(row.speedup for _, row in rows))
    reference = label_width + 360 / maximum
    title = html.escape(title_text)
    binding = f' data-run-id="{html.escape(identity)}"' if identity is not None else ""
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-labelledby="title description"{binding}>',
        f'<title id="title">{title}</title>',
        f'<desc id="description">{html.escape(description)}</desc>',
        '<g font-family="sans-serif" font-size="14" fill="#222222">',
        f'<text x="16" y="25">{title}</text>',
    ]
    for index, (label, row) in enumerate(rows):
        y = 48 + 32 * index
        length = row.speedup / maximum * 360
        lines.extend(
            [
                f'<text x="{label_width - 12}" y="{y + 17}" text-anchor="end">{html.escape(label)}</text>',
                f'<rect x="{label_width}" y="{y}" width="{length:.6f}" height="24" fill="#267394"/>',
                f'<text x="{label_width + length + 8:.6f}" y="{y + 17}">{row.speedup:.6g}</text>',
            ]
        )
    lines.extend(
        [
            f'<path d="M {reference:.6f} 40 V {height - 65}" stroke="#555555" stroke-dasharray="4 4"/>',
            f'<text x="16" y="{height - 20}">{html.escape(caption)}</text>',
            "</g>",
            "</svg>",
        ]
    )
    return ("\n".join(lines) + "\n").encode("utf-8")


def _publication_name(name: str) -> str:
    relative_path(name)
    return _string(name, "publication path")


def _relative_link(document: str, target: str) -> str:
    """URL-encode a POSIX path relative to a publication document."""
    return quote(posixpath.relpath(target, posixpath.dirname(document) or "."), safe="/.")


def _path(root: Path, name: str, *, directory: bool = False) -> Path:
    _publication_name(name)
    path = root / name
    if any(item.is_symlink() or item.is_junction() for item in (path, *path.parents) if item.is_relative_to(root)):
        raise ValueError(f"publication path must not contain a symlink or junction: {name}")
    if not path.resolve().is_relative_to(root):
        raise ValueError(f"publication path must remain inside the root: {name}")
    if path.exists() and not (path.is_dir() if directory else path.is_file()):
        kind = "directory" if directory else "regular file"
        raise ValueError(f"publication path must be a {kind}: {name}")
    return path


def _inventory_case_sensitive(context: Mapping[str, str]) -> bool:
    """Recover the measured glob rule, falling back to the native rule for older evidence."""
    match context.get("phase-source-case-sensitive"):
        case "true":
            return True
        case "false":
            return False
        case None:
            return os.name != "nt"
        case _:
            raise ValueError("invalid phase-source-case-sensitive value in measured provenance")


def _inventory(root: Path, patterns: tuple[str, ...], *, case_sensitive: bool = os.name != "nt") -> tuple[str, ...]:
    paths: set[str] = set()
    for pattern in patterns:
        # Validate traversal before allowing glob expansion; wildcard components
        # intentionally remain patterns until the selected paths are validated.
        _relative_path(pattern, patterns=True)
        found = list(_glob_paths(root, pattern, case_sensitive=case_sensitive))
        if not found:
            raise ValueError(f"source pattern has no matches: {pattern}")
        for path in found:
            name = path.relative_to(root).as_posix()
            _path(root, name)
            if not path.is_file():
                raise ValueError(f"source input is missing or not a regular file: {name}")
            paths.add(name)
    _validate_distinct_paths(tuple(root / path for path in paths))
    return tuple(sorted(paths))


@dataclass(frozen=True, slots=True)
class GlobCheck:
    """Root-relative glob patterns and their complete expected file inventory.

    Every selected path must also have validated bytes in the planner's inputs.
    Re-expansion before publication detects additions as well as removals.
    """

    patterns: tuple[str, ...]
    paths: tuple[str, ...]
    case_sensitive: bool = field(default=True, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.case_sensitive, bool):
            raise ValueError("glob check case_sensitive must be a boolean")
        if isinstance(self.patterns, (str, bytes)) or isinstance(self.paths, (str, bytes)):
            raise ValueError("glob check requires nonempty pattern and path sequences")
        object.__setattr__(self, "patterns", tuple(_string(pattern, "glob pattern") for pattern in self.patterns))
        paths = tuple(_publication_name(path) for path in self.paths)
        if not self.patterns or not paths:
            raise ValueError("glob check requires nonempty pattern and path sequences")
        if len(set(paths)) != len(paths):
            raise ValueError("glob check paths must be unique")
        object.__setattr__(self, "paths", tuple(sorted(paths)))


@dataclass(frozen=True, slots=True)
class GitCheck:
    """Required local tag, exact blob paths, and optional measured commit identity.

    Paths are root-relative POSIX names. An empty inventory requires a revision.
    No fetch, Git filters, or missing/future-tag fallback occurs.
    """

    tag: str
    paths: tuple[str, ...] = ()
    revision: str | None = None
    allow_missing: bool = False

    def __post_init__(self) -> None:
        _string(self.tag, "publication tag")
        if type(self.allow_missing) is not bool:
            raise ValueError("allow_missing must be a boolean")
        if self.allow_missing and STABLE_TAG.fullmatch(self.tag) is None:
            raise ValueError("future publication tags must use canonical stable vX.Y.Z syntax")
        if isinstance(self.paths, (str, bytes)):
            raise ValueError("Git check paths must be a sequence of file names")
        paths = tuple(_publication_name(path) for path in self.paths)
        if len(set(paths)) != len(paths) or (not paths and self.revision is None):
            raise ValueError("Git check requires unique paths or a source revision")
        if self.revision is not None and _OBJECT_ID.fullmatch(self.revision) is None:
            raise ValueError("Git check revision must be a full lowercase commit ID")
        object.__setattr__(self, "paths", paths)


def _artifact_batches(files: Mapping[str, bytes]) -> Iterable[list[str]]:
    """Bound both Windows command length and retained blob bytes, allowing a large file alone."""
    paths = []
    arguments = payload = 0
    for path, data in files.items():
        length = len(os.fsencode(path)) + 3  # include quotes and separator
        if paths and (arguments + length > 16_384 or payload + len(data) > 8 * 1024 * 1024):
            yield paths
            paths = []
            arguments = payload = 0
        paths.append(path)
        arguments += length
        payload += len(data)
    if paths:
        yield paths


def verify_tagged_files(root: Path, tag: str, files: Mapping[str, bytes], *, revision: str | None = None) -> str:
    """Require exact stored blob bytes and, optionally, the tag's commit identity.

    Return the resolved commit. Read-only Git calls bypass text conversion and
    clean/smudge filters and replacement objects. The root must be the repository root. Missing tags,
    non-blob objects, or byte differences fail, including LF versus CRLF.
    """
    check = GitCheck(tag, tuple(files), revision)
    for data in files.values():
        if not isinstance(data, bytes):
            raise TypeError("tagged publication contents must be bytes")

    if git_inspect._local_git(root, "rev-parse", "--show-prefix").strip():
        raise ValueError("tag verification requires the Git repository root")
    reference = f"refs/tags/{check.tag}"
    try:
        git_inspect._local_git(root, "check-ref-format", reference)
    except subprocess.CalledProcessError:
        raise ValueError(f"invalid publication tag: {tag}") from None
    try:
        commit = _resolve_local_commit(root, reference)
    except subprocess.CalledProcessError as error:
        raise ValueError(f"publication requires the existing local tag {tag}") from error
    if revision is not None and revision != commit:
        raise ValueError(f"tag {tag} does not identify the recorded source revision {revision}")
    for paths in _artifact_batches(files):
        listing = git_inspect._local_git(root, "ls-tree", "-z", "--long", commit, "--", *paths)
        entries = {}
        for row in listing.split(b"\0"):
            if row:
                header, path_bytes = row.split(b"\t", 1)
                mode, kind, oid, size = header.split()
                if mode in (b"100644", b"100755") and kind == b"blob":
                    entries[os.fsdecode(path_bytes)] = (oid, int(size))
        for path in paths:
            if path not in entries:
                raise ValueError(f"tag {tag} does not contain a regular publication artifact {path}")
            if entries[path][1] != len(files[path]):
                raise ValueError(f"tag {tag} does not contain the exact publication artifact {path}")
        try:
            blobs = git_inspect._read_blobs(root, (entries[name][0] for name in paths), git_inspect._local_git)
        except (ValueError, subprocess.CalledProcessError) as error:
            raise ValueError(f"tag {tag} does not contain the exact publication artifacts") from error
        for path in paths:
            if blobs[entries[path][0]] != files[path]:
                raise ValueError(f"tag {tag} does not contain the exact publication artifact {path}")
    return commit


@dataclass(frozen=True, slots=True)
class RunSelectionCheck:
    """Complete retained history and its content-derived latest run identity.

    Revalidation catches newly added or partial run directories as well as
    changed pointer/input bytes. The archive remains read-only in this plan.
    """

    archive: str
    identity: str

    def __post_init__(self) -> None:
        _publication_name(self.archive)
        if re.fullmatch(r"[0-9a-f]{64}", self.identity) is None:
            raise ValueError("run selection requires a content-derived SHA-256 identity")


@dataclass(frozen=True, slots=True)
class PublicationPlan:
    """Validated candidate bytes from plan_publication; retain exclusive writer control.

    ``outputs`` and ``originals`` are immutable root-relative path/byte tuples.
    Originals include every input, reference, and output (None means absent).
    Construct through the planner; this record is not an authentication boundary.
    """

    root: Path
    outputs: tuple[tuple[str, bytes], ...]
    originals: tuple[tuple[str, bytes | None], ...]
    git_checks: tuple[GitCheck, ...]
    glob_checks: tuple[GlobCheck, ...] = ()
    run_checks: tuple[RunSelectionCheck, ...] = ()
    preparation_checks: tuple[str, ...] = ()
    correctness_check: tuple[str, str] | None = None

    @property
    def changed_paths(self) -> tuple[Path, ...]:
        """Return output paths whose planned bytes differ from the captured originals."""
        original = dict(self.originals)
        return tuple(self.root / name for name, data in self.outputs if original[name] != data)


def _snapshot_files(root: Path, names: tuple[str, ...]) -> dict[str, bytes | None]:
    # Reject aliases and duplicates before building the mapping. Recheck links at each read.
    _validate_distinct_paths(tuple(_path(root, name) for name in names))
    return {name: _read_if_present(_path(root, name)) for name in names}


def plan_outputs(root: Path, outputs: Mapping[str, bytes], *, inputs: Mapping[str, bytes], immutable: Iterable[str] = ()) -> PublicationPlan:
    """Snapshot a fully rendered multi-output publication without writing files.

    Inputs may overlap outputs only when their exact bytes remain unchanged.
    Immutable outputs may be absent or identical. The returned plan uses the
    same stale-input, rollback and recovery behavior as document publication.
    """
    root = root.resolve(strict=True)
    if not outputs or not inputs:
        raise ValueError("output publication requires candidates and validated inputs")
    if any(not isinstance(data, bytes) for data in (*outputs.values(), *inputs.values())):  # ty: ignore[redundant-condition-strict]  Runtime boundary also protects untyped callers.
        raise TypeError("publication inputs and outputs must be bytes")
    if isinstance(immutable, str):
        raise ValueError("immutable files must be an iterable of output names")
    protected_names = tuple(immutable)
    if set(protected_names) - outputs.keys():
        raise ValueError("immutable files must be publication outputs")
    names = tuple(dict.fromkeys((*inputs, *outputs)))
    originals = _snapshot_files(root, names)
    for name, expected in inputs.items():
        if originals[name] != expected or (name in outputs and outputs[name] != expected):
            raise ValueError(f"validated input changed or would be overwritten: {name}")
    for name in protected_names:
        if originals[name] is not None and originals[name] != outputs[name]:
            raise ValueError(f"immutable output differs: {name}")
    plan = PublicationPlan(root, tuple(outputs.items()), tuple(originals.items()), ())
    _verify_plan(plan)
    return plan


def plan_publication(
    root: Path,
    document: str,
    markers: MarkerPair,
    content: str,
    *,
    inputs: Mapping[str, bytes],
    figures: Mapping[str, bytes] | None = None,
    references: Iterable[ReleaseRule] = (),
    git_checks: Iterable[GitCheck] = (),
    glob_checks: Iterable[GlobCheck] = (),
    run_checks: Iterable[RunSelectionCheck] = (),
    formatter: str | None = None,
) -> PublicationPlan:
    """Validate all candidates without writes, directories, measurement, or network.

    Consumer adapters validate evidence schemas and scientific eligibility first,
    then supply the exact validated input bytes. Inputs must remain unchanged and
    must not alias outputs. Fixed-value ReleaseRules assert current package/report
    identities and publication links; rules against outputs inspect candidates.
    GitChecks verify configured input/reference/candidate blobs before publication.
    GlobChecks require complete selected inventories whose bytes are in inputs.
    """
    root = root.resolve(strict=True)
    if not inputs:
        raise ValueError("publication requires retained evidence inputs")
    glob_checks = tuple(glob_checks)
    run_checks = tuple(run_checks)
    for check in glob_checks:
        if set(check.paths) - inputs.keys():
            raise ValueError("glob checks require every selected path in validated inputs")
    figure_bytes: dict[str, bytes] = {} if figures is None else dict(figures)
    writes = (document, *figure_bytes)
    for check in run_checks:
        _validate_distinct_paths((root / check.archive, *(_path(root, name) for name in writes)))
    originals = _snapshot_files(root, (*writes, *inputs))
    for name, expected in inputs.items():
        if not isinstance(expected, bytes):
            raise TypeError("validated publication inputs must be bytes")
        if originals[name] != expected:
            raise ValueError(f"retained publication input changed or is missing: {name}")
    original = originals[document]
    if original is None:
        raise FileNotFoundError(f"publication document is missing: {document}")
    outputs = {document: replace_section(original, markers, content), **figure_bytes}
    if any(not isinstance(data, bytes) for data in outputs.values()):  # ty: ignore[redundant-condition-strict]  Check figure bytes from untyped callers.
        raise TypeError("publication outputs must be bytes")
    if formatter is not None:
        from research_repo_tools.postprocess_changelog import format_markdown

        if formatter not in inputs:
            raise ValueError("formatter configuration must be a snapshotted publication input")
        outputs[document] = format_markdown(
            outputs[document].decode("utf-8"),
            _path(root, document),
            _path(root, formatter),
            candidates={_path(root, name): data for name, data in figure_bytes.items()},
        ).encode("utf-8")
        # Formatting must retain exactly one valid pair of document markers.
        replace_section(outputs[document], markers, content)
    for rule in references:
        if not isinstance(rule.replacement, FixedValue):
            raise ValueError("publication references require fixed-value ReleaseRules")
        if rule.path not in originals:
            originals[rule.path] = _path(root, rule.path).read_bytes()
        data = outputs.get(rule.path, originals[rule.path])
        if data is None:
            raise ValueError(f"publication reference is missing: {rule.path}")
        if any(match.group("value") != rule.replacement.value for match in rule.matches(data.decode("utf-8"))):
            raise ValueError(f"{rule.path}: publication reference does not match {rule.replacement.value!r}")
    _validate_distinct_paths(tuple(_path(root, name) for name in originals))
    plan = PublicationPlan(root, tuple(outputs.items()), tuple(originals.items()), tuple(git_checks), glob_checks, run_checks)
    _verify_plan(plan)
    return plan


def _verify_snapshots(plan: PublicationPlan) -> None:
    _validate_distinct_paths(tuple(_path(plan.root, name) for name, _ in plan.originals))
    for name, expected in plan.originals:
        if _read_if_present(_path(plan.root, name)) != expected:
            raise ValueError(f"publication input or output changed after planning: {name}")
    if plan.correctness_check is not None:
        from research_repo_tools.validation import verify_acquired_correctness

        verify_acquired_correctness(plan.root, *plan.correctness_check)


def _verify_plan(plan: PublicationPlan) -> None:
    _verify_snapshots(plan)
    for check in plan.glob_checks:
        if _inventory(plan.root, check.patterns, case_sensitive=check.case_sensitive) != check.paths:
            raise ValueError("publication source inventory changed after planning")
    for check in plan.run_checks:
        from research_repo_tools.complete_runs import run_identity
        from research_repo_tools.run_reports import load_latest_run

        if run_identity(load_latest_run(plan.root, check.archive)) != check.identity:
            raise ValueError("retained run selection changed after planning")
    for name in plan.preparation_checks:
        from research_repo_tools.performance_release import parse_preparation

        parse_preparation(_path(plan.root, name).read_bytes()).verify(plan.root)
    available = {name: data for name, data in plan.originals if data is not None} | dict(plan.outputs)
    for check in plan.git_checks:
        missing = set(check.paths) - available.keys()
        if missing:
            raise ValueError(f"Git publication checks select unknown files: {sorted(missing)}")
        if check.allow_missing and not _local_tag_exists(plan.root, check.tag):
            continue
        verify_tagged_files(plan.root, check.tag, {name: available[name] for name in check.paths}, revision=check.revision)


def publish_publication(plan: PublicationPlan) -> tuple[Path, ...]:
    """Recheck snapshots/tags and publish changed outputs in one shared transaction.

    Recheck file snapshots after staging as well, before the first replacement.
    Shares replace_many's rollback/recovery contract. Requires exclusive writer
    control; snapshot checks do not provide locking or crash atomicity.
    """
    _verify_plan(plan)
    original = dict(plan.originals)
    changed = {plan.root / name: data for name, data in plan.outputs if data != original[name]}
    replace_many(changed, verify=lambda: _verify_snapshots(plan))
    return tuple(changed)


def preview_publication(plan: PublicationPlan) -> str:
    """Return diffs of proposed UTF-8 outputs, or digest summaries for binary bytes."""
    original = dict(plan.originals)
    chunks = []
    for name, data in plan.outputs:
        before = original[name]
        if before == data:
            continue
        try:
            chunks.append(_text_diff(before, data, fromfile=f"a/{name}", tofile=f"b/{name}"))
        except UnicodeError:
            chunks.append(f"{name}: SHA-256 {sha256(before) if before is not None else '(absent)'} -> {sha256(data)}\n")
    return "".join(chunks)
