"""Validate synchronized release metadata against the package version."""

import argparse
import glob
import os
import re
import stat
import subprocess
import sys
import tomllib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Literal, cast

from packaging.utils import canonicalize_name

from research_repo_tools._diagnostics import CommandParser, workflow_diagnostic
from research_repo_tools._parsed_values import is_string_mapping
from research_repo_tools.archive_changelog import ParsedChangelog, parse_changelog
from research_repo_tools.config import Config, ReleasePolicy, load
from research_repo_tools.files import _workspace_matches
from research_repo_tools.release_tags import SEMVER_PATTERN
from research_repo_tools.toml_source import inherits_workspace, key_line

SKIP_DIRS = frozenset(
    {
        ".git",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tmp_pycache",
        ".venv",
        "archive",
        "archives",
        "target",
        "tests",
    }
)
SKIP_MARKDOWN_FILES = frozenset({"CHANGELOG.md"})

# Semgrep 1.175.0 falls back to tree-sitter for this alias; that parser
# mishandles rf-string prefixes, so standalone regex f-strings below use escapes.
type ParsedObject = dict[str, object]


class ReleaseCheckError(ValueError):
    """Raised when release metadata cannot be parsed unambiguously."""


def _require_parsed_object(value: object, context: str) -> ParsedObject:
    """Return *value* as a TOML object or raise with context."""
    if not is_string_mapping(value):
        msg = f"{context} is not a TOML object"
        raise ReleaseCheckError(msg)
    return value


def _read_toml(path: Path) -> ParsedObject:
    """Parse *path* as TOML and return its root table."""
    data: object = tomllib.loads(path.read_text(encoding="utf-8"))
    return _require_parsed_object(data, str(path))


def _require_table(data: ParsedObject, key: str, path: Path) -> ParsedObject:
    """Return a required child TOML table."""
    table = data.get(key)
    if not is_string_mapping(table):
        msg = f"{path} is missing a [{key}] table"
        raise ReleaseCheckError(msg)
    return table


def _require_string(data: ParsedObject, key: str, context: str) -> str:
    """Return a required string field."""
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        msg = f"{context} is missing a string {key}"
        raise ReleaseCheckError(msg)
    return value


@dataclass(frozen=True, slots=True)
class PackageInfo:
    """Package identity that defines the expected release version."""

    name: str | None
    version: str


@dataclass(frozen=True, slots=True)
class PythonProjectInfo:
    """Python support-package identity used to locate its uv lock entry."""

    name: str
    version: str


class ReferenceKind(StrEnum):
    """A release surface whose version must match the package manifest."""

    CARGO_ADD = "cargo add command"
    CARGO_LOCK = "Cargo.lock root package"
    CHANGELOG = "latest generated changelog release"
    CHANGELOG_COMPARISON = "current changelog comparison target"
    CITATION = "CITATION.cff version"
    DEPENDENCY_SNIPPET = "documentation dependency snippet"
    PYPROJECT = "pyproject.toml project"
    UV_LOCK = "uv.lock editable package"


@dataclass(frozen=True, slots=True)
class VersionReference:
    """A parsed release-version reference with source location."""

    path: Path
    line: int
    version: str
    kind: ReferenceKind
    text: str


@dataclass(frozen=True, slots=True)
class VersionMismatch:
    """A release-version reference that does not match the package manifest."""

    reference: VersionReference
    package: PackageInfo


class MetadataKind(StrEnum):
    """A release metadata field that must agree across publication surfaces."""

    CHANGELOG_DATE = "latest changelog release date"
    CITATION_DATE = "CITATION.cff date-released"
    CITATION_DOI = "CITATION.cff concept DOI"
    README_DOI = "README DOI badge target"
    REFERENCES_DOI = "REFERENCES.md concept DOI"


@dataclass(frozen=True, slots=True)
class MetadataReference:
    """A parsed non-version release metadata reference with source location."""

    path: Path
    line: int
    value: str
    kind: MetadataKind
    text: str


@dataclass(frozen=True, slots=True)
class MetadataMismatch:
    """A release metadata reference that differs from its canonical value."""

    reference: MetadataReference
    expected: str


def _read_python_project_info(pyproject_toml: Path) -> PythonProjectInfo:
    """Read the Python support package name and version."""
    project = _require_table(_read_toml(pyproject_toml), "project", pyproject_toml)
    return PythonProjectInfo(
        name=_require_string(project, "name", f"{pyproject_toml} [project]"),
        version=_require_string(project, "version", f"{pyproject_toml} [project]"),
    )


def _checked_metadata_file(path: Path, checkout: Path | None) -> Path:
    # The checkout itself may have a directory alias. Validate files against
    # its physical root, retaining the caller's spelling for unbounded reads.
    selected = path
    if checkout is not None:
        physical = checkout.resolve()
        if path.absolute().is_relative_to(checkout.absolute()):
            path = physical / path.absolute().relative_to(checkout.absolute())
        selected = path.resolve()
        if selected != Path(os.path.abspath(path)) or not selected.is_relative_to(physical):
            raise ReleaseCheckError(f"release metadata must be a repository-contained regular file: {path}")
    if not stat.S_ISREG(path.stat(follow_symlinks=checkout is None).st_mode):
        raise ReleaseCheckError(f"release metadata must be a regular file: {path}")
    return selected


def _optional_metadata_file(path: Path, checkout: Path | None) -> Path | None:
    try:
        return _checked_metadata_file(path, checkout)
    except FileNotFoundError:
        return None


def _cargo_workspace(package: Path, *, checkout: Path | None) -> tuple[Path, list[Path]]:
    """Resolve the version and lock owner together with its member manifests."""
    selected = _checked_metadata_file(package / "Cargo.toml", checkout) if checkout is not None else package.resolve() / "Cargo.toml"
    package = selected.parent
    limit = checkout.resolve() if checkout is not None else None
    declaration = _read_toml(selected).get("package", {})
    explicit = declaration.get("workspace") if is_string_mapping(declaration) else None
    if explicit is not None:
        if not isinstance(explicit, str) or Path(explicit).is_absolute():
            raise ReleaseCheckError(f"{selected}: package.workspace must be a relative path")
        if limit is None:
            # In an extracted workspace the relative declaration can identify
            # its enclosing root. Membership is checked against that manifest.
            declared = Path(os.path.abspath(package / explicit))
            archive_root = declared if package.is_relative_to(declared) else package
            limit = next((path for path in (package, *package.parents) if (path / ".git").exists()), archive_root)
        owner = _checked_metadata_file(package / explicit / "Cargo.toml", limit).parent
    else:
        for owner in (package, *package.parents):
            if (owner / "Cargo.toml").is_file() and "workspace" in _read_toml(_checked_metadata_file(owner / "Cargo.toml", limit or owner)):
                break
            if owner == limit or (owner / ".git").exists():
                return package, []
        else:
            return package, []

    members = workspace_member_manifests(owner, checkout=limit or owner)
    if package == owner or selected in members:
        return owner, members
    if explicit is not None:
        raise ReleaseCheckError(f"{selected}: package.workspace does not include this member: {owner}")
    return package, []


def _cargo_version_source(root: Path, data: ParsedObject, *, checkout: Path | None) -> tuple[Path, str, ParsedObject]:
    manifest = root / "Cargo.toml"
    if "package" in data:
        package = _require_table(data, "package", manifest)
        if not inherits_workspace(package.get("version")):
            return manifest, "package", package
        if "workspace" not in data:
            owner, _ = _cargo_workspace(root, checkout=checkout)
            manifest = owner / "Cargo.toml"
            data = _read_toml(manifest)
    return manifest, "workspace.package", _require_table(_require_table(data, "workspace", manifest), "package", manifest)


def _resolve_package_kind(root: Path, kind: str) -> Literal["cargo", "python"]:
    if kind not in ("auto", "cargo", "python"):
        raise ValueError("package kind must be auto, cargo or python")
    return "cargo" if kind == "cargo" or (kind == "auto" and (root / "Cargo.toml").is_file()) else "python"


def read_package_info(root: Path, *, kind: Literal["auto", "cargo", "python"] = "auto", checkout: Path | None = None) -> PackageInfo:
    """Read an explicit ecosystem, or preserve Cargo-first automatic selection.

    Python selection reads static PEP 621 name/version even beside a virtual
    Cargo workspace. It never executes a backend to resolve dynamic metadata.
    """
    cargo = root / "Cargo.toml"
    if _resolve_package_kind(root, kind) == "cargo":
        cargo = _checked_metadata_file(cargo, checkout)
        data = _read_toml(cargo)
        name = _require_string(_require_table(data, "package", cargo), "name", str(cargo)) if "package" in data else None
        manifest, _, version_source = _cargo_version_source(cargo.parent, data, checkout=checkout)
        return PackageInfo(name, _require_string(version_source, "version", str(manifest)))
    project = _read_python_project_info(_checked_metadata_file(root / "pyproject.toml", checkout))
    return PackageInfo(project.name, project.version)


def configured_metadata_policy(config: Config) -> ReleasePolicy:
    """Use the configured native package location for release metadata; changelogs stay at the Git root."""
    return _configured_metadata_selection(config)[0]


def _configured_metadata_selection(config: Config) -> tuple[ReleasePolicy, tuple[str, ...]]:
    """Keep the optional selector paths with the policy so plans can detect newly created selectors."""
    if config.publishing is None:
        return config.release, ()
    from research_repo_tools.release_interfaces import _native_policy_bytes, _parse_evidence_policy
    from research_repo_tools.release_workflow import _NATIVE, _WORKFLOW, _configuration

    options = _configuration(config)
    native_path = options.get("native-policy", _NATIVE)
    selectors = (_WORKFLOW, native_path)
    try:
        payload = _native_policy_bytes(config.root, native_path)
    except FileNotFoundError:
        if "native-policy" in options:
            raise
        return config.release, selectors
    native = _parse_evidence_policy(payload)
    policy = replace(config.release, package_path="" if native.path_in_vcs == "." else native.path_in_vcs, package_kind=native.package_kind)
    return policy, selectors


def package_version_reference(
    root: Path, package: PackageInfo, *, kind: Literal["auto", "cargo", "python"] = "auto", checkout: Path | None = None
) -> tuple[Path, int]:
    """Locate the version declaration and its physical line in the relevant package manifest."""
    cargo = root / "Cargo.toml"
    if _resolve_package_kind(root, kind) == "cargo":
        cargo = _checked_metadata_file(cargo, checkout)
        manifest, table, _ = _cargo_version_source(cargo.parent, _read_toml(cargo), checkout=checkout)
        return manifest, _toml_table_key_line(manifest, table, "version")
    project = _checked_metadata_file(root / "pyproject.toml", checkout)
    return project, _toml_table_key_line(project, "project", "version")


def _local_cargo_dependencies(manifest: Path, root: Path, workspace_deps: ParsedObject) -> Iterator[Path]:
    from research_repo_tools.dependency_graphs import _cargo_dependencies

    document = _read_toml(manifest)
    if manifest.parent != root and "workspace" in document:
        raise ReleaseCheckError(f"multiple Cargo workspace roots: {root} and {manifest.parent}")
    if "package" not in document:
        return
    explicit = _require_table(document, "package", manifest).get("workspace")
    if explicit is not None and (not isinstance(explicit, str) or Path(explicit).is_absolute() or (manifest.parent / explicit).resolve() != root):
        raise ReleaseCheckError(f"{manifest}: package.workspace must refer to the owning workspace by relative path: {root}")
    # A workspace dependency joins only when a member actually uses it.
    document.pop("workspace", None)
    for name, dependency in _cargo_dependencies(document):
        base = manifest.parent
        if dependency.get("workspace") is True:
            inherited = workspace_deps.get(name)
            if not is_string_mapping(inherited):
                continue
            dependency, base = inherited, root
        path = dependency.get("path")
        if isinstance(path, str):
            if Path(path).is_absolute() and Path(path).is_relative_to(root):
                raise ReleaseCheckError(f"{manifest}: use a relative path for a release workspace dependency: {path}")
            yield Path(os.path.abspath(base / path))


def _cargo_member_paths(root: Path, pattern: str) -> list[Path]:
    """Cargo looks up literal components natively and compares wildcard components case-sensitively."""
    relative = Path(pattern)
    if relative.anchor:
        raise ReleaseCheckError(f"workspace member must use a relative path: {pattern}")
    return _workspace_matches(root, relative)


def workspace_member_manifests(root: Path, *, checkout: Path | None = None) -> list[Path]:
    """Resolve declared and transitive local workspace members within the release checkout."""
    document = _read_toml(_checked_metadata_file(root / "Cargo.toml", checkout))
    if "workspace" not in document:
        return []
    workspace = _require_parsed_object(document["workspace"], "workspace")

    def path_patterns(field: str) -> list[str]:
        patterns = workspace.get(field, [])
        if not isinstance(patterns, list) or any(not isinstance(pattern, str) or not pattern for pattern in patterns):
            raise ReleaseCheckError(f"workspace.{field} must be an array of nonempty path patterns")
        return cast(list[str], patterns)

    # Cargo gives literal member declarations precedence over excludes. For
    # glob-selected and implicit members, exclusions apply to entire subtrees.
    root = root.resolve()
    boundary = checkout.resolve() if checkout is not None else root
    excluded = tuple((root / path).resolve() for path in path_patterns("exclude"))
    patterns = path_patterns("members")
    literal_members = {(root / pattern).resolve() for pattern in patterns if not glob.has_magic(pattern)}

    def excluded_member(directory: Path) -> bool:
        manifest = directory / "Cargo.toml"
        return any(manifest.is_relative_to(path) for path in excluded) and not any(manifest.is_relative_to(path) for path in literal_members)

    pending = [root / "Cargo.toml"]
    for pattern in patterns:
        matched = _cargo_member_paths(root, pattern)
        if not matched:
            raise ReleaseCheckError(f"workspace member not found: {pattern}")
        pending.extend(
            _checked_metadata_file(directory / "Cargo.toml", boundary)
            for directory in matched
            if directory.is_dir() and not excluded_member(directory.resolve())
        )

    workspace_deps = _require_parsed_object(workspace.get("dependencies", {}), "workspace.dependencies")
    seen: set[Path] = set()
    while pending:
        manifest = pending.pop()
        if manifest in seen:
            continue
        seen.add(manifest)
        for directory in _local_cargo_dependencies(manifest, root, workspace_deps):
            if not directory.is_relative_to(boundary) or excluded_member(directory):
                continue
            if directory.is_relative_to(root):
                member = _checked_metadata_file(directory / "Cargo.toml", boundary)
            else:
                # A sibling path dependency is only a workspace member if it
                # explicitly joins this workspace (or is in workspace.members).
                member = _optional_metadata_file(directory / "Cargo.toml", boundary)
                if member is None:
                    continue
                other = _require_table(_read_toml(member), "package", member).get("workspace")
                if not isinstance(other, str) or (directory / other).resolve() != root:
                    continue
            pending.append(member)
    return sorted(seen - {root / "Cargo.toml"})


def cargo_lock_references(root: Path, package: PackageInfo, *, checkout: Path | None = None) -> list[VersionReference]:
    """Locate release-owned Cargo lock entries without touching dependencies."""
    cargo = _optional_metadata_file(root / "Cargo.toml", checkout)
    if cargo is None:
        return []
    workspace_root, members = _cargo_workspace(root, checkout=checkout)
    lock = _optional_metadata_file(workspace_root / "Cargo.lock", checkout or workspace_root)
    if lock is None:
        return []
    data = _read_toml(cargo)
    root_package = data.get("package")
    references: list[VersionReference] = [_cargo_lock_reference(lock, package)] if root_package is not None else []
    if isinstance(root_package, dict) and not inherits_workspace(root_package.get("version")):
        return references
    if workspace_root != root.resolve():
        cargo = workspace_root / "Cargo.toml"
        data = _read_toml(cargo)
    seen = {package.name} if root_package is not None else set()
    manifests = [cargo, *members] if "package" in data else members
    for manifest in manifests:
        data = _require_table(_read_toml(manifest), "package", manifest)
        if not inherits_workspace(data.get("version")):
            continue
        name = _require_string(data, "name", str(manifest))
        if name not in seen:
            references.append(_cargo_lock_reference(lock, PackageInfo(name, package.version)))
            seen.add(name)
    return references


def _toml_table_key_line(path: Path, table_name: str, key: str) -> int:
    """Return the line number for *key* in a TOML table."""
    try:
        return key_line(path.read_text(encoding="utf-8"), table_name, key)
    except ValueError as error:
        raise ReleaseCheckError(f"{path} {error}") from error


def _version_reference(path: Path, line: int, version: str, kind: ReferenceKind) -> VersionReference:
    """Build a version reference and include the source line text."""
    lines = path.read_text(encoding="utf-8").split("\n")
    if not 1 <= line <= len(lines):
        msg = f"{path} has no line {line} for {kind}"
        raise ReleaseCheckError(msg)
    return VersionReference(path=path, line=line, version=version, kind=kind, text=lines[line - 1].strip())


def _package_entries(path: Path) -> list[ParsedObject]:
    """Return TOML ``[[package]]`` entries from a lockfile."""
    packages = _read_toml(path).get("package")
    if not isinstance(packages, list):
        msg = f"{path} is missing [[package]] entries"
        raise ReleaseCheckError(msg)
    return [_require_parsed_object(package, f"{path} [[package]] entry {index}") for index, package in enumerate(packages, start=1)]


def _array_table_key_line(path: Path, table_name: str, table_index: int, key: str) -> int:
    """Return the line for *key* inside the requested array-table entry."""
    try:
        return key_line(path.read_text(encoding="utf-8"), table_name, key, index=table_index)
    except ValueError as error:
        raise ReleaseCheckError(f"{path} {error}") from error


def _single_package_reference(
    path: Path,
    entries: list[ParsedObject],
    candidate_indices: list[int],
    package_name: str,
    kind: ReferenceKind,
) -> VersionReference:
    """Return the only matching package reference or raise on ambiguity."""
    if len(candidate_indices) != 1:
        msg = f"{path} must contain exactly one {kind} named {package_name!r}; found {len(candidate_indices)}"
        raise ReleaseCheckError(msg)
    index = candidate_indices[0]
    version = _require_string(entries[index], "version", f"{path} [[package]] entry {index + 1}")
    line = _array_table_key_line(path, "package", index, "version")
    return _version_reference(path, line, version, kind)


def _cargo_lock_reference(path: Path, package: PackageInfo) -> VersionReference:
    """Return the root package reference from Cargo.lock."""
    assert package.name is not None
    entries = _package_entries(path)
    candidates = [index for index, entry in enumerate(entries) if entry.get("name") == package.name and "source" not in entry]
    return _single_package_reference(path, entries, candidates, package.name, ReferenceKind.CARGO_LOCK)


def _pyproject_reference(path: Path, project: PythonProjectInfo) -> VersionReference:
    """Return the Python project version reference."""
    line = _toml_table_key_line(path, "project", "version")
    return _version_reference(path, line, project.version, ReferenceKind.PYPROJECT)


def _uv_lock_reference(path: Path, project: PythonProjectInfo, member: str) -> VersionReference:
    """Return the editable Python project reference from uv.lock."""
    entries = _package_entries(path)
    candidates: list[int] = []
    for index, entry in enumerate(entries):
        source = entry.get("source")
        name = entry.get("name")
        if (
            isinstance(name, str)
            and canonicalize_name(name) == canonicalize_name(project.name)
            and is_string_mapping(source)
            and (source.get("editable") == member or source.get("virtual") == member)
        ):
            candidates.append(index)
    return _single_package_reference(path, entries, candidates, project.name, ReferenceKind.UV_LOCK)


_CITATION_VERSION_RE = re.compile(r"^version:\s*(?P<quote>['\"]?)(?P<version>[0-9A-Za-z][0-9A-Za-z.+-]*)(?P=quote)\s*(?:#.*)?$")


def _citation_reference(path: Path) -> VersionReference:
    """Return the single top-level CITATION.cff version reference."""
    references: list[VersionReference] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1):
        if not line.startswith("version:"):
            continue
        match = _CITATION_VERSION_RE.fullmatch(line)
        if match is None:
            msg = f"{path}:{line_number}: top-level version must be a non-empty scalar"
            raise ReleaseCheckError(msg)
        references.append(_version_reference(path, line_number, match.group("version"), ReferenceKind.CITATION))
    if len(references) != 1:
        msg = f"{path} must contain exactly one top-level version; found {len(references)}"
        raise ReleaseCheckError(msg)
    return references[0]


def _parsed_changelog(path: Path) -> ParsedChangelog:
    """Use the same validated, fence-aware heading grammar as archiving."""
    try:
        return parse_changelog(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ReleaseCheckError(f"{path}: {error}") from error


def _changelog_reference(path: Path) -> VersionReference:
    """Return the first generated release heading from CHANGELOG.md."""
    parsed = _parsed_changelog(path)
    if parsed.release_headings:
        heading = parsed.release_headings[0]
        line = path.read_text(encoding="utf-8").split("\n")[heading.line - 1]
        return VersionReference(path=path, line=heading.line, version=heading.version, kind=ReferenceKind.CHANGELOG, text=line.strip())
    msg = f"{path} has no generated release heading"
    raise ReleaseCheckError(msg)


def _metadata_reference(path: Path, line: int, value: str, kind: MetadataKind, text: str) -> MetadataReference:
    """Build a metadata reference while preserving its diagnostic context."""
    return MetadataReference(path=path, line=line, value=value, kind=kind, text=text.strip())


def _single_reference(references: list[MetadataReference], path: Path, description: str) -> MetadataReference:
    """Require exactly one parsed metadata reference."""
    if len(references) != 1:
        location = f":{references[0].line}" if references else ""
        lines = f" at lines {', '.join(str(reference.line) for reference in references)}" if references else ""
        msg = f"{path}{location} must contain exactly one {description}; found {len(references)}{lines}"
        raise ReleaseCheckError(msg)
    return references[0]


def _citation_scalars(path: Path, names: Sequence[str], *, optional: Sequence[str] = ()) -> dict[str, tuple[str, int, str]]:
    """Parse unambiguous top-level citation scalars with their source locations."""
    import yaml
    from yaml.nodes import MappingNode, Node, ScalarNode

    text = path.read_bytes().decode("utf-8")
    try:
        document = yaml.compose(text, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError) as error:
        raise ReleaseCheckError(f"{path}: invalid citation YAML: {error}") from error
    if not isinstance(document, MappingNode):
        raise ReleaseCheckError(f"{path}: expected a top-level YAML mapping")
    fields: dict[str, list[tuple[Node, int]]] = {}
    for key, value in document.value:
        if not isinstance(key, ScalarNode) or key.tag != "tag:yaml.org,2002:str" or not isinstance(key.value, str) or key.value == "<<":
            raise ReleaseCheckError(f"{path}: merge or nonscalar top-level field")
        fields.setdefault(key.value, []).append((value, key.start_mark.line + 1))
    for name in dict.fromkeys((*fields, *names)):
        entries = fields.get(name, [])
        if len(entries) != 1:
            location = f":{entries[0][1]}" if entries else ""
            lines = f" at lines {', '.join(str(line) for _, line in entries)}" if entries else ""
            raise ReleaseCheckError(f"{path}{location} must contain exactly one top-level {name}; found {len(entries)}{lines}")
    result = {}
    source_lines = text.splitlines()
    for name in dict.fromkeys((*names, *(name for name in optional if name in fields))):
        value, line = fields[name][0]
        tags = {"tag:yaml.org,2002:str"} | ({"tag:yaml.org,2002:timestamp"} if name == "date-released" else set())
        if not isinstance(value, ScalarNode) or value.tag not in tags or not isinstance(value.value, str) or not value.value or value.style in ("|", ">"):
            raise ReleaseCheckError(f"{path}:{line}: top-level {name} must be a valid non-empty scalar")
        result[name] = (value.value, line, source_lines[line - 1])
    return result


def _citation_metadata_reference(
    path: Path, field: str, value_pattern: str, kind: MetadataKind, *, values: dict[str, tuple[str, int, str]] | None = None
) -> MetadataReference:
    """Return one non-empty top-level scalar from CITATION.cff."""
    value, line, text = (_citation_scalars(path, (field,)) if values is None else values)[field]
    if re.fullmatch(value_pattern, value) is None:
        raise ReleaseCheckError(f"{path}:{line}: top-level {field} must be a valid non-empty scalar")
    return _metadata_reference(path, line, value, kind, text)


def _citation_doi_reference(path: Path, *, values: dict[str, tuple[str, int, str]] | None = None) -> MetadataReference:
    """Return the stable concept DOI from CITATION.cff."""
    return _citation_metadata_reference(path, "doi", r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+", MetadataKind.CITATION_DOI, values=values)


def _citation_date_reference(path: Path, *, values: dict[str, tuple[str, int, str]] | None = None) -> MetadataReference:
    """Return and validate the release date from CITATION.cff."""
    reference = _citation_metadata_reference(path, "date-released", r"\d{4}-\d{2}-\d{2}", MetadataKind.CITATION_DATE, values=values)
    try:
        date.fromisoformat(reference.value)
    except ValueError as error:
        msg = f"{path}:{reference.line}: date-released is not a valid calendar date: {reference.value}"
        raise ReleaseCheckError(msg) from error
    return reference


def _changelog_date_reference(path: Path, version: str) -> MetadataReference | None:
    """Return the validated date on the current package-version heading."""
    for heading in _parsed_changelog(path).release_headings:
        if heading.version != version:
            continue
        if heading.date is None:
            raise ReleaseCheckError(f"{path}:{heading.line}: current-version heading must contain exactly one ISO release date")
        line = path.read_text(encoding="utf-8").split("\n")[heading.line - 1]
        return _metadata_reference(path, heading.line, heading.date, MetadataKind.CHANGELOG_DATE, line)
    return None


_README_DOI_RE = re.compile(r"\[!\[DOI\]\([^)]*\)\]\(https://doi\.org/(?P<doi>10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\)")


def _readme_doi_reference(path: Path) -> MetadataReference | None:
    """Return the DOI targeted by the README badge."""
    references: list[MetadataReference] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1):
        matches = list(_README_DOI_RE.finditer(line))
        if line.count("[![DOI]") != len(matches):
            raise ReleaseCheckError(f"{path}:{line_number}: malformed DOI badge target")
        for match in matches:
            references.append(_metadata_reference(path, line_number, match.group("doi"), MetadataKind.README_DOI, line))
    return _single_reference(references, path, "DOI badge target") if references else None


_REFERENCES_DOI_RE = re.compile(r"^- DOI: <https://doi\.org/(?P<doi>10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)>\s*$")


def _references_doi_reference(path: Path) -> MetadataReference | None:
    """Return the concept DOI entry from REFERENCES.md."""
    dois: list[MetadataReference] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1):
        match = _REFERENCES_DOI_RE.fullmatch(line)
        if match is None:
            if line.startswith("- DOI:"):
                raise ReleaseCheckError(f"{path}:{line_number}: malformed concept DOI entry; expected - DOI: <https://doi.org/...>")
            continue
        dois.append(_metadata_reference(path, line_number, match.group("doi"), MetadataKind.REFERENCES_DOI, line))
    return _single_reference(dois, path, "concept DOI entry") if dois else None


def _changelog_comparison_references(path: Path, version: str) -> list[VersionReference]:
    """Return comparison targets whose link label is the current version."""
    comparison_re = re.compile(rf"^\[{re.escape(version)}\]:\s+\S+/compare/v{SEMVER_PATTERN}\.\.\.v(?P<version>{SEMVER_PATTERN})(?:\s|$)")
    references: list[VersionReference] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1):
        match = comparison_re.match(line)
        if match is not None:
            references.append(_version_reference(path, line_number, match.group("version"), ReferenceKind.CHANGELOG_COMPARISON))
    return references


def _iter_markdown_files(root: Path, policy: ReleasePolicy | None = None) -> list[Path]:
    """Return active Markdown files that can carry current release references."""

    def fail_traversal(error: OSError) -> None:
        raise ReleaseCheckError(f"cannot inspect active Markdown: {error}") from error

    markdown_files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=fail_traversal):
        relative_dir = Path(dirpath).relative_to(root)
        dirnames[:] = [dirname for dirname in dirnames if not (set((relative_dir / dirname).parts) & SKIP_DIRS)]
        markdown_files.extend(Path(dirpath) / filename for filename in filenames if filename.endswith(".md") and filename not in SKIP_MARKDOWN_FILES)
    return sorted(
        (path for path in markdown_files if policy is None or not policy.excludes(path.relative_to(root).as_posix())),
        key=lambda path: path.relative_to(root).as_posix(),
    )


def _dependency_regex(package_name: str) -> re.Pattern[str]:
    """Build a regex for Cargo dependency snippets naming *package_name*."""
    escaped_name = re.escape(package_name)
    return re.compile(f'(?<![\\w.-]){escaped_name}\\s*=\\s*(?:"(?P<plain>[^"]+)"|\\{{[^}}]*version\\s*=\\s*"(?P<table>[^"]+)"[^}}]*\\}})')


def _dependency_references(path: Path, package_name: str) -> list[VersionReference]:
    """Return dependency snippet references in a Markdown file."""
    dependency_re = _dependency_regex(package_name)
    references: list[VersionReference] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1):
        for match in dependency_re.finditer(line):
            references.append(
                VersionReference(
                    path=path,
                    line=line_number,
                    version=match.group("plain") or match.group("table"),
                    kind=ReferenceKind.DEPENDENCY_SNIPPET,
                    text=line.strip(),
                )
            )
    return references


def _cargo_add_regex(package_name: str) -> re.Pattern[str]:
    """Build a regex for versioned cargo-add commands naming *package_name*."""
    escaped_name = re.escape(package_name)
    return re.compile(f"(?<![\\w.-])cargo\\s+add\\b[^`\\n]*?(?<![\\w.-]){escaped_name}@(?P<version>[^\\s`]+)")


def _cargo_add_references(path: Path, package_name: str) -> list[VersionReference]:
    """Return versioned cargo-add command references in a Markdown file."""
    cargo_add_re = _cargo_add_regex(package_name)
    references: list[VersionReference] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), start=1):
        references.extend(
            VersionReference(path, line_number, match.group("version"), ReferenceKind.CARGO_ADD, line.strip()) for match in cargo_add_re.finditer(line)
        )
    return references


def _uv_workspace(project: Path, checkout: Path) -> tuple[Path, list[Path]]:
    """Locate the selected project's shared lock and the manifests that establish its ownership."""
    from research_repo_tools.dependency_policy import project_manifests

    selected = project / "pyproject.toml"
    manifests: list[Path] = []
    for owner in (project, *project.parents):
        manifest = owner / "pyproject.toml"
        if manifest.is_file():
            manifest = _checked_metadata_file(manifest, checkout)
            manifests.append(manifest)
            tool = _read_toml(manifest).get("tool", {})
            uv = tool.get("uv", {}) if is_string_mapping(tool) else {}
            if is_string_mapping(uv) and "workspace" in uv:
                return (owner if owner == project or selected in project_manifests(owner, "python") else project), manifests
        if owner == checkout:
            break
    return project, manifests


def python_version_references(
    root: Path, *, kind: Literal["auto", "cargo", "python"] = "auto", packaged_only: bool = False, checkout: Path | None = None
) -> list[VersionReference]:
    """Locate declared Python versions and their optional local uv lock entry."""
    path = _optional_metadata_file(root / "pyproject.toml", checkout)
    if path is None:
        return []
    if checkout is not None:
        root, checkout = path.parent, checkout.resolve()
    document = _read_toml(path)
    if "project" not in document:
        return []
    tool = document.get("tool", {})
    uv = tool.get("uv", {}) if is_string_mapping(tool) else {}
    packaged = uv.get("package") if is_string_mapping(uv) else None
    if packaged_only and packaged is not True and "build-system" not in document:
        return []
    if kind != "python" and (packaged_only or (root / "Cargo.toml").is_file()) and packaged is False:
        # A dependency-only Python environment is not another released package.
        # Keep its own project/lock identity independent of the Rust release.
        return []
    project = _read_python_project_info(path)
    references = [_pyproject_reference(path, project)]
    owner = _uv_workspace(root, checkout)[0] if checkout is not None and root != checkout else root
    lock = _optional_metadata_file(owner / "uv.lock", checkout or owner)
    if lock is not None:
        references.append(_uv_lock_reference(lock, project, root.relative_to(owner).as_posix()))
    return references


def release_python_references(root: Path, package_root: Path, kind: Literal["auto", "cargo", "python"]) -> list[VersionReference]:
    """Include an explicitly packaged Python distribution at the root of a nested Cargo release."""
    references = python_version_references(package_root, kind=kind, checkout=root)
    if package_root != root and kind != "python" and (package_root / "Cargo.toml").is_file():
        references.extend(python_version_references(root, packaged_only=True, checkout=root))
    return references


def _version_references(root: Path, package: PackageInfo, policy: ReleasePolicy | None = None, *, allow_unreleased: bool = False) -> list[VersionReference]:
    """Collect all current-release references that should match the package manifest."""
    changelog_path = root / "CHANGELOG.md"
    package_root = root / policy.package_path if policy is not None else root
    cargo = (policy is None or policy.package_kind != "python") and (package_root / "Cargo.toml").is_file()
    references: list[VersionReference] = cargo_lock_references(package_root, package, checkout=root) if cargo else []
    references.extend(release_python_references(root, package_root, policy.package_kind if policy is not None else "auto"))
    parsed = _parsed_changelog(changelog_path)
    if not allow_unreleased or parsed.release_headings or parsed.unreleased is None:
        references.append(_changelog_reference(changelog_path))
    if (root / "CITATION.cff").is_file():
        references.append(_citation_reference(root / "CITATION.cff"))
    references.extend(_changelog_comparison_references(changelog_path, package.version))
    if package.name is not None and cargo:
        for path in _iter_markdown_files(root, policy):
            references.extend(_dependency_references(path, package.name))
            references.extend(_cargo_add_references(path, package.name))
    return references


def find_version_mismatches(root: Path, *, policy: ReleasePolicy | None = None, allow_unreleased: bool = False) -> list[VersionMismatch]:
    """Return release-version references that differ from the package manifest."""
    package = read_package_info(root / policy.package_path, kind=policy.package_kind, checkout=root) if policy is not None else read_package_info(root)
    return [
        VersionMismatch(reference=reference, package=package)
        for reference in _version_references(root, package, policy, allow_unreleased=allow_unreleased)
        if reference.version != package.version
    ]


def find_release_metadata_mismatches(root: Path, *, policy: ReleasePolicy | None = None) -> list[MetadataMismatch]:
    """Return DOI and release-date references that disagree across release surfaces."""
    policy = load(root=root).release if policy is None else policy
    package = read_package_info(root / policy.package_path, kind=policy.package_kind, checkout=root)
    citation = root / "CITATION.cff"
    citation_values = _citation_scalars(citation, ("date-released",), optional=("doi",)) if citation.is_file() else None
    citation_date = _citation_date_reference(citation, values=citation_values) if citation_values is not None else None
    changelog_date = _changelog_date_reference(root / "CHANGELOG.md", package.version)
    expected: list[tuple[MetadataReference, str]] = []
    if citation_values is not None and "doi" in citation_values:
        citation_doi = _citation_doi_reference(citation, values=citation_values)
        doi = citation_doi.value
        for path, reader in (
            (root / "README.md", _readme_doi_reference),
            (root / "REFERENCES.md", _references_doi_reference),
        ):
            if path.is_file():
                reference = reader(path)
                if reference is not None:
                    expected.append((reference, doi))
    if policy.final_changelog and changelog_date is None:
        raise ReleaseCheckError("final release requires the current changelog heading")
    if policy.final_changelog and citation.is_file() and citation_date is None:
        raise ReleaseCheckError("final release requires CITATION.cff date-released")
    if changelog_date is not None and citation_date is not None:
        expected.insert(0, (citation_date, changelog_date.value))
    return [MetadataMismatch(reference=reference, expected=value) for reference, value in expected if reference.value != value]


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = CommandParser(
        prog="release-check",
        description="Check release metadata and active version references against the package manifest.",
        suggest_on_error=True,
        color=False,
    )
    parser.add_argument("root", nargs="?", type=Path, default=Path.cwd(), help="Repository root to check (default: current directory)")
    return parser.parse_args(argv)


def check(root: Path, *, policy: ReleasePolicy | None = None, previous_tag: str | None = None, quiet: bool = False) -> int:
    """Report release metadata problems on stderr and suppress success output when quiet."""
    from research_repo_tools.releases import check_release

    try:
        result = check_release(root, policy=policy, previous_tag=previous_tag)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Could not check release-version synchronization: {workflow_diagnostic(str(error))}", file=sys.stderr)
        return 1
    if result.problems:
        print("Release-version references are out of sync or release policy failed:", file=sys.stderr)
        for problem in result.problems:
            print(f"  {workflow_diagnostic(str(problem))}", file=sys.stderr)
        return 1
    if not quiet:
        print(f"Release metadata is synchronized at {result.discovery.package.version}.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Validate release metadata and report the synchronized version."""
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    return check(args.root)


if __name__ == "__main__":
    sys.exit(main())
