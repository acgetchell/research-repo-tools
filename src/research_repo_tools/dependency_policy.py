"""Declarative dependency projects and immutable input observations.

The canonical dependency-sources.toml travels with source, lock and evidence.
It is read by every release boundary, including when no pyproject.toml exists.
"""

import hashlib
import os
import stat
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from research_repo_tools._parsed_values import typed_entries
from research_repo_tools.cargo_fingerprint import _config_directories, _config_includes
from research_repo_tools.dependency_build_policy import SourceBuildPolicy, parse_build_policy
from research_repo_tools.dependency_sources import (
    Ecosystem,
    GitCommit,
    IndexedRelease,
    RegistryRelease,
    Source,
    parse_source,
    relative_directory,
    string,
    table,
)
from research_repo_tools.files import _workspace_matches
from research_repo_tools.toml_source import uv_settings

POLICY_FILE = "dependency-sources.toml"
MAX_SNAPSHOT_FILES = 10000
MAX_SNAPSHOT_FILE_BYTES = 32 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class DependencyProject:
    """A project boundary within the checkout and the package directories that it owns."""

    ecosystem: Ecosystem
    directory: str = "."
    owned: tuple[str, ...] = (".",)
    cargo_owner: DependencyProject | None = None
    index_sources: tuple[IndexedRelease, ...] = ()

    def __post_init__(self) -> None:
        if self.ecosystem not in ("python", "cargo"):
            raise ValueError("dependency project ecosystem must be python or cargo")
        relative_directory(self.directory)
        if isinstance(self.owned, (str, bytes)):
            raise ValueError("release-owned must be a sequence of workspace directories")
        object.__setattr__(self, "owned", tuple(relative_directory(value) for value in self.owned))
        if not self.owned or len(set(self.owned)) != len(self.owned):
            raise ValueError("release-owned must contain distinct workspace directories")
        sources = typed_entries(self.index_sources, IndexedRelease, "index-sources")
        if sources and self.ecosystem != "python":
            raise ValueError("index-sources requires Python index release declarations")
        if len({(s.package, s.marker) for s in sources}) != len(sources):
            raise ValueError("a Python package and source marker must select exactly one index")
        if len({(s.package, s.url, s.version) for s in sources}) != len(sources):
            raise ValueError("declare each package, index URL and version once using a combined marker")
        if len({(s.index, s.url) for s in sources}) != len({s.index for s in sources}):
            raise ValueError("a Python index name cannot select multiple URLs")
        object.__setattr__(self, "index_sources", sources)
        owner = self.cargo_owner
        if owner is not None and (
            not isinstance(owner, DependencyProject)
            or self.ecosystem != "cargo"
            or owner.ecosystem != "cargo"
            or self.owned != (".",)
            or owner.owned != (".",)
            or owner.cargo_owner is not None
            or self.directory == owner.directory
            or not PurePosixPath(self.directory).is_relative_to(PurePosixPath(owner.directory))
        ):
            raise ValueError("cargo-owner must identify a separate enclosing Cargo project owning its root package")


@dataclass(frozen=True, slots=True)
class SourceSelection:
    """A named choice of package source for one declared dependency project."""

    name: str
    project: DependencyProject
    source: Source

    def __post_init__(self) -> None:
        string(self.name, "source selection name")
        if not isinstance(self.project, DependencyProject) or not isinstance(self.source, (RegistryRelease, GitCommit)):
            raise ValueError("source selection requires a dependency project and a package source")
        if self.source.ecosystem != self.project.ecosystem:
            raise ValueError("source ecosystem must match its project")


@dataclass(frozen=True, slots=True)
class DependencyPolicy:
    """The checkout's declared projects, dependency source selections, and source-build rules."""

    projects: tuple[DependencyProject, ...]
    selections: tuple[SourceSelection, ...]
    source_builds: SourceBuildPolicy | None = None

    def __post_init__(self) -> None:
        projects = typed_entries(self.projects, DependencyProject, "dependency projects")
        selections = typed_entries(self.selections, SourceSelection, "dependency source selections")
        if not projects or len(set(projects)) != len(projects):
            raise ValueError("dependency policy requires distinct projects")
        if len({(p.ecosystem, p.directory) for p in projects}) != len(projects):
            raise ValueError("a project cannot have competing release-owned boundaries")
        if any(p.cargo_owner is not None and p.cargo_owner not in projects for p in projects):
            raise ValueError("cargo-owner must name a declared Cargo project")
        if any(s.project not in projects for s in selections):
            raise ValueError("source must name a configured project")
        if len({s.name for s in selections}) != len(selections):
            raise ValueError("source selection names must be unique")
        if len({(s.project, s.source.package) for s in selections}) != len(selections):
            raise ValueError("a package cannot have competing source selections")
        if self.source_builds is not None:
            if not isinstance(self.source_builds, SourceBuildPolicy):
                raise TypeError("source builds require a SourceBuildPolicy")
            python_projects = [p for p in projects if p.ecosystem == "python"]
            if len(python_projects) != 1 and not any(p.directory == "." for p in python_projects):
                raise ValueError("source builds in a multi-project policy require a declared root Python project")
        object.__setattr__(self, "projects", projects)
        object.__setattr__(self, "selections", selections)


def _index_sources(value: object) -> tuple[IndexedRelease, ...]:
    if not isinstance(value, list):
        raise ValueError("index-sources must be an array of tables")
    result = []
    for entry in value:
        data = table(entry, "index source")
        required = {"package", "version", "index", "url", "artifact-hosts"}
        if set(data) not in (required, required | {"marker"}):
            raise ValueError("index source requires package, version, index, url, artifact-hosts and optional marker")
        hosts = data["artifact-hosts"]
        if not isinstance(hosts, list):
            raise ValueError("index artifact-hosts must be a list")
        result.append(
            IndexedRelease(
                "python",
                string(data["package"], "index package"),
                string(data["version"], "index version"),
                string(data["index"], "index name"),
                string(data["url"], "index URL"),
                tuple(string(host, "artifact host") for host in hosts),
                string(data["marker"], "index source marker") if "marker" in data else None,
            )
        )
    return tuple(result)


def parse_policy(value: object) -> DependencyPolicy:
    """Validate project ownership, source selections, and source-build policy as one declaration."""
    return parse_named_policy(value)[0]


def parse_named_policy(value: object) -> tuple[DependencyPolicy, dict[str, DependencyProject]]:
    """Retain the validated project names for consumers selecting a subset of the policy."""
    data = table(value, "dependency policy")
    if set(data) - {"schema", "projects", "sources", "source-builds"} or type(data.get("schema")) is not int or data["schema"] != 1:
        raise ValueError("dependency policy requires schema = 1 and only projects/sources/source-builds")
    projects: dict[str, DependencyProject] = {}
    owners: dict[str, str] = {}
    for name, raw in table(data.get("projects"), "projects").items():
        project = table(raw, "dependency project")
        if set(project) - {"cargo-owner", "ecosystem", "directory", "release-owned", "index-sources"}:
            raise ValueError("unknown dependency project field")
        ecosystem = project.get("ecosystem")
        if ecosystem not in ("python", "cargo"):
            raise ValueError("dependency project ecosystem must be python or cargo")
        owned = project.get("release-owned", ["."])
        if not isinstance(owned, list) or any(not isinstance(path, str) for path in owned):
            raise ValueError("release-owned must be a list of workspace directories")
        projects[name] = DependencyProject(
            "python" if ecosystem == "python" else "cargo",
            relative_directory(project.get("directory", ".")),
            tuple(owned),
            index_sources=_index_sources(project.get("index-sources", [])),
        )
        if "cargo-owner" in project:
            owners[name] = string(project["cargo-owner"], "cargo-owner")
    for name, owner in owners.items():
        if owner not in projects or owner in owners:
            raise ValueError("cargo-owner must name a declared Cargo project without its own cargo-owner")
        projects[name] = replace(projects[name], cargo_owner=projects[owner])
    selections = []
    for name, raw in table(data.get("sources", {}), "sources").items():
        selection = dict(table(raw, "source selection"))
        project_name = string(selection.pop("project", None), "source project")
        if project_name not in projects:
            raise ValueError("source must name a configured project")
        project = projects[project_name]
        source = parse_source({"ecosystem": project.ecosystem, **selection})
        selections.append(SourceSelection(name, project, source))
    builds = parse_build_policy(data.get("source-builds"))
    return DependencyPolicy(tuple(projects.values()), tuple(selections), builds), projects


def load_policy(root: Path) -> DependencyPolicy | None:
    """Read and validate the checkout's dependency policy, or return None when absent."""
    return observe_policy(root)[0]


def observe_policy(root: Path) -> tuple[DependencyPolicy | None, InputSnapshot]:
    """Parse only the bounded bytes captured for a subsequent input check."""
    path = root / POLICY_FILE
    payload = _read_input(path, min(MAX_SNAPSHOT_FILE_BYTES, MAX_SNAPSHOT_BYTES))
    snapshot = InputSnapshot(((path, payload),), _environment())
    return (None if payload is None else parse_policy(tomllib.loads(payload.decode("utf-8")))), snapshot


def inside(root: Path, relative: str) -> Path:
    """Join a portable policy path to the checkout and reject resolved paths outside it."""
    path = root / relative_directory(relative)
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("dependency paths must stay within the observed checkout")
    return path


def project_manifests(root: Path, ecosystem: Ecosystem) -> tuple[Path, ...]:
    """Enumerate declared workspace membership without executing consumer code."""
    name = "pyproject.toml" if ecosystem == "python" else "Cargo.toml"
    manifest = root / name
    if manifest.is_symlink():
        raise ValueError("workspace manifest must be a regular file, not a symlink")
    document = tomllib.loads(manifest.read_text(encoding="utf-8"))
    owner = uv_settings(document) if ecosystem == "python" else document
    workspace = table(owner.get("workspace", {}), "workspace")
    members, excludes = workspace.get("members", []), workspace.get("exclude", [])
    if not isinstance(members, list) or not isinstance(excludes, list) or any(not isinstance(item, str) for item in (*members, *excludes)):
        raise ValueError("workspace members/exclude must be path patterns")
    paths: set[Path] = set()
    omitted: set[Path] = set()
    for patterns, destination in ((excludes, omitted), (members, paths)):
        for pattern in patterns:
            relative = relative_directory(pattern, patterns=True)
            for match in _workspace_matches(root, Path(relative)):
                candidate = match / name
                if not candidate.resolve().is_relative_to(root.resolve()):
                    raise ValueError("workspace members must stay inside the project")
                if candidate.is_file():
                    destination.add(candidate.resolve())
    root_manifest = manifest.resolve()
    member_manifests = paths - omitted - {root_manifest}
    if ecosystem == "python":
        member_manifests = {path for path in member_manifests if uv_settings(tomllib.loads(path.read_text(encoding="utf-8"))).get("managed") is not False}
    return tuple(sorted({root_manifest, *member_manifests}, key=str))


def configuration_paths(root: Path, ecosystem: Ecosystem) -> tuple[Path, ...]:
    """List candidate resolver configuration paths whose presence or contents can affect verification."""
    if ecosystem == "python":
        return tuple(parent / "uv.toml" for parent in (root, *root.parents))
    return tuple(path for path, _ in _cargo_configuration(root, os.environ))


def _cargo_configuration(root: Path, env: Mapping[str, str]) -> Iterator[tuple[Path, dict[str, object] | None]]:
    """Walk Cargo inputs once, retaining optional absences for snapshot verification."""
    budget = _InputBudget()
    identities: dict[Path, Path | None] = {}

    def candidates() -> Iterator[tuple[Path, bool]]:
        for directory in _config_directories(root, env):
            legacy = directory / "config"
            yield legacy, True
            if identities[legacy] is None:
                yield directory / "config.toml", True

    # Each frame holds the unconsumed edges of one active file. A completed
    # file can be shared by any number of parents without expanding it again.
    active: dict[Path | None, Iterator[tuple[Path, bool]]] = {None: candidates()}
    while active:
        parent = next(reversed(active))
        edge = next(active[parent], None)
        if edge is None:
            del active[parent]
            continue
        path, optional = edge
        first_visit = path not in identities
        payload = budget.read(path) if first_visit else None
        if first_visit:
            identities[path] = path.resolve(strict=True) if payload is not None else None
        identity = identities[path]
        if identity is None:
            if not optional:
                raise ValueError(f"missing required Cargo include: {path}")
            if first_visit:
                yield path, None
        elif identity in active:
            raise ValueError("Cargo build configuration contains an include cycle")
        elif payload is not None:
            document = table(tomllib.loads(payload.decode("utf-8")), "Cargo configuration")
            active[identity] = _config_includes(path, document)
            yield path, document


def _read_input(path: Path, limit: int) -> bytes | None:
    try:
        metadata = path.lstat()
    except FileNotFoundError, NotADirectoryError:
        return None
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"dependency input must be a regular file, not a symlink: {path}")
    if metadata.st_size > limit:
        raise ValueError(f"dependency snapshot exceeds the per-file or aggregate byte limit: {path}")
    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ValueError(f"dependency snapshot exceeds the per-file or aggregate byte limit: {path}")
    return content


class _InputBudget:
    """Apply the same read limits during discovery and exact snapshot capture."""

    def __init__(self) -> None:
        self.remaining = MAX_SNAPSHOT_BYTES
        self.count = 0

    def read(self, path: Path) -> bytes | None:
        if self.count >= MAX_SNAPSHOT_FILES:
            raise ValueError("dependency snapshot exceeds the file-count limit")
        self.count += 1
        content = _read_input(path, min(MAX_SNAPSHOT_FILE_BYTES, self.remaining))
        if content is not None:
            self.remaining -= len(content)
        return content


def _bounded_inputs(paths: Iterable[Path]) -> Iterator[tuple[Path, bytes | None]]:
    """Read each distinct path once within the dependency snapshot limits."""
    seen = set()
    budget = _InputBudget()
    for path in paths:
        if path not in seen:
            seen.add(path)
            yield path, budget.read(path)


@dataclass(frozen=True, slots=True)
class InputSnapshot:
    """Exact bytes and absence assertions, rechecked around all effects."""

    files: tuple[tuple[Path, bytes | None], ...]
    environment: tuple[tuple[str, str], ...]

    @classmethod
    def capture(cls, paths: tuple[Path, ...]) -> InputSnapshot:
        """Capture bounded input bytes, absent paths, and the resolver environment."""
        return cls(tuple(_bounded_inputs(paths)), _environment())

    @property
    def digest(self) -> str:
        """Hash path identities, file contents or absence, and the captured environment."""
        digest = hashlib.sha256()
        for path, payload in self.files:
            for value in (str(path).encode("utf-8"), b"absent" if payload is None else b"present" + payload):
                digest.update(len(value).to_bytes(8))
                digest.update(value)
        digest.update(repr(self.environment).encode("utf-8"))
        return digest.hexdigest()

    def verify(self) -> None:
        """Reject changes to the captured paths, their presence, or the resolver environment."""
        if InputSnapshot.capture(tuple(path for path, _ in self.files)) != self:
            raise ValueError("dependency inputs changed; revalidate source, locks and downstream evidence")


def _environment() -> tuple[tuple[str, str], ...]:
    return tuple(
        sorted((key, value) for key, value in os.environ.items() if key.upper().startswith(("UV_", "CARGO_", "RUST")) or key.upper() in {"PATH", "VIRTUAL_ENV"})
    )
