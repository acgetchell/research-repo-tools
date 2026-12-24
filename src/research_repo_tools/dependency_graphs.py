"""Inert uv/Cargo source inspection and native locked graph verification."""

import os
import subprocess
import tempfile
import tomllib
from collections import ChainMap
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import assert_never
from urllib.parse import parse_qs, unquote, urlsplit

from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from research_repo_tools._dependency_observation import retain_guard
from research_repo_tools._git_checkout import _in_checkout
from research_repo_tools._python_extras import extra_keys
from research_repo_tools.cargo_fingerprint import _cargo_home, _require_workspace_lock, _require_workspace_lock_env
from research_repo_tools.dependency_policy import (
    POLICY_FILE,
    DependencyProject,
    InputSnapshot,
    _cargo_configuration,
    configuration_paths,
    inside,
    project_manifests,
)
from research_repo_tools.dependency_progress import report
from research_repo_tools.dependency_sources import (
    GitCommit,
    IndexedRelease,
    RegistryRelease,
    Source,
    SourceProvider,
    VerifiedSource,
    exact_version,
    index_url,
    locked_index_url,
    locked_python_artifacts,
    package_name,
    string,
    table,
    verify_source,
)
from research_repo_tools.evidence import _digest, _load_json, _string
from research_repo_tools.python_locks import equivalent_resolution_markers
from research_repo_tools.toml_source import inherits_workspace, uv_settings

PYPI = "https://pypi.org/simple"
CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"


@dataclass(frozen=True, slots=True)
class _RegistryDependency:
    source: RegistryRelease

    @property
    def version(self) -> str:
        return self.source.version


@dataclass(frozen=True, slots=True)
class LockedPythonDependency(_RegistryDependency):
    """A Python registry release and the artifact identities in its uv lock."""

    artifacts: tuple[tuple[str, str, int | None], ...]

    def __post_init__(self) -> None:
        if not isinstance(self.source, RegistryRelease) or self.source.ecosystem != "python":
            raise ValueError("a locked Python registry dependency requires a Python release")
        if not isinstance(self.artifacts, (list, tuple)) or not self.artifacts:
            raise ValueError("a locked Python registry dependency requires at least one artifact")
        entries = []
        urls = set()
        for row in self.artifacts:
            if not isinstance(row, (list, tuple)) or len(row) != 3:
                raise ValueError("locked artifacts require URL, SHA-256 and size")
            url, digest, size = row
            if size is not None and (type(size) is not int or size <= 0):
                raise ValueError("locked artifact size must be a positive integer when present")
            _string(url, "locked artifact URL")
            if url in urls:
                raise ValueError("duplicate locked artifact URL")
            urls.add(url)
            entries.append((url, _digest(digest, "locked artifact"), size))
        object.__setattr__(self, "artifacts", tuple(entries))


@dataclass(frozen=True, slots=True)
class LockedCargoDependency(_RegistryDependency):
    """A crates.io release and the required archive checksum from Cargo.lock."""

    checksum: str

    def __post_init__(self) -> None:
        if not isinstance(self.source, RegistryRelease) or self.source.ecosystem != "cargo":
            raise ValueError("a locked Cargo registry dependency requires a Cargo release")
        _digest(self.checksum, "Cargo registry lock requires an archive SHA-256")


@dataclass(frozen=True, slots=True)
class LockedGitDependency:
    """A development commit and the package version selected by the resolver."""

    source: GitCommit
    version: str

    def __post_init__(self) -> None:
        if not isinstance(self.source, GitCommit):
            raise ValueError("a locked Git dependency requires a commit")
        exact_version(self.source.ecosystem, self.version)


type LockedDependency = LockedPythonDependency | LockedCargoDependency | LockedGitDependency


@dataclass(frozen=True, slots=True)
class DependencyGraph:
    """A project's locked dependencies and owned packages bound to the inputs captured during inspection."""

    project: DependencyProject
    root: Path
    snapshot: InputSnapshot
    manifests: tuple[Path, ...]
    dependencies: tuple[LockedDependency, ...]
    owned: tuple[tuple[str, str, Path], ...]
    checkout: Path


def _records(value: object, context: str) -> tuple[dict[str, object], ...]:
    if not isinstance(value, list):
        raise ValueError(f"{context} must be an array of tables")
    return tuple(table(item, context) for item in value)


def _requirements(document: dict[str, object]) -> Iterator[Requirement]:
    from research_repo_tools.python_resolution import constraint_requirements

    project = table(document.get("project", {}), "project")
    uv = uv_settings(document)
    groups = table(document.get("dependency-groups", {}), "dependency-groups")
    optional = table(project.get("optional-dependencies", {}), "optional-dependencies")
    extra_keys(optional)
    arrays = [
        project.get("dependencies", []),
        *groups.values(),
        *optional.values(),
        table(document.get("build-system", {}), "build-system").get("requires", []),
    ]
    arrays.append(uv.get("dev-dependencies", []))
    arrays.extend(constraint_requirements(uv, key) for key in ("constraint-dependencies", "override-dependencies", "build-constraint-dependencies"))
    for entries in arrays:
        if not isinstance(entries, list):
            raise ValueError("Python dependency declarations must be arrays")
        for entry in entries:
            if isinstance(entry, dict) and set(entry) == {"include-group"} and isinstance(entry["include-group"], str) and entry["include-group"] in groups:
                continue
            yield Requirement(string(entry, "Python requirement"))


def _cargo_dependencies(document: dict[str, object]) -> Iterator[tuple[str, dict[str, object]]]:
    sections = [document, table(document.get("workspace", {}), "workspace")]
    sections.extend(table(value, "Cargo target") for value in table(document.get("target", {}), "target").values())
    for section in sections:
        for kind in ("dependencies", "build-dependencies", "dev-dependencies"):
            for name, raw in table(section.get(kind, {}), kind).items():
                yield name, {"version": raw} if isinstance(raw, str) else table(raw, "Cargo dependency")


def _check_configuration(root: Path, ecosystem: str, snapshot: InputSnapshot) -> None:
    """Reject source-affecting overrides using the same captured inputs as the graph."""
    prefixes = ("UV_",) if ecosystem == "python" else ("CARGO_", "RUSTC", "RUSTDOC", "RUSTUP_TOOLCHAIN")
    allowed = {
        "UV_CACHE_DIR",
        "UV_PYTHON_INSTALL_DIR",
        "UV_PROJECT_ENVIRONMENT",
        "UV_PYTHON",
        "UV_PYTHON_DOWNLOADS",
        "UV_NO_PROGRESS",
        "UV_RUN_RECURSION_DEPTH",
        "UV_TOOL_BIN_DIR",
        "UV_TOOL_DIR",
        "CARGO_HOME",
        "CARGO_TARGET_DIR",
        "CARGO_TERM_COLOR",
        "CARGO_NET_GIT_FETCH_WITH_CLI",
        "CARGO_NET_OFFLINE",
        "CARGO_BUILD_JOBS",
        "RUSTUP_TOOLCHAIN",
    }
    for key, value in snapshot.environment:
        if value and key.upper().startswith(prefixes) and key.upper() not in allowed:
            raise ValueError(f"dependency proof does not support environment override {key}")
    captured = dict(snapshot.files)
    for path in configuration_paths(root, "python" if ecosystem == "python" else "cargo"):
        if path not in captured:
            raise ValueError("dependency configuration paths changed during capture; revalidate source and locks")
        payload = captured[path]
        if payload is None:
            continue
        if ecosystem == "python":
            raise ValueError("dependency proof requires project-local pyproject.toml uv configuration; uv.toml is unsupported")
        data = tomllib.loads(payload.decode("utf-8"))
        _require_workspace_lock(data)
        if set(data) & {"source", "registries", "registry", "paths", "patch", "replace", "env", "unstable"}:
            raise ValueError("Cargo source replacement, path/registry overrides and injected environment are unsupported for release proof")
        if set(table(data.get("build", {}), "Cargo build")) & {"rustc", "rustc-wrapper", "rustc-workspace-wrapper", "rustdoc"}:
            raise ValueError("Cargo compiler wrappers are unsupported for inert dependency inspection")


def _git_source(ecosystem: str, name: str, value: str) -> GitCommit:
    parsed = urlsplit(value.removeprefix("git+"))
    query = parse_qs(parsed.query, keep_blank_values=True)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "github.com"
        or set(query) - ({"rev", "subdirectory"} if ecosystem == "python" else {"rev"})
        or query.get("rev") != [parsed.fragment]
        or len(query.get("subdirectory", ["."])) != 1
    ):
        raise ValueError("locked development source requires an exact GitHub rev and identical resolved commit")
    return GitCommit(
        "python" if ecosystem == "python" else "cargo",
        name,
        parsed.path.removeprefix("/").removesuffix(".git"),
        parsed.fragment,
        query.get("subdirectory", ["."])[0],
    )


def _index_declarations(uv: dict[str, object], project: DependencyProject) -> set[tuple[str, str]]:
    """Match each effective named index to an explicit project authorization."""
    allowed = {(source.index, source.url) for source in project.index_sources}
    declared = set()
    for entry in _records(uv.get("index", []), "uv indexes"):
        identity = (string(entry.get("name"), "index name"), index_url(entry.get("url")))
        if set(entry) != {"name", "url", "explicit"} or entry.get("explicit") is not True or identity not in allowed or identity in declared:
            raise ValueError("uv index differs from the explicit release index policy")
        declared.add(identity)
    return declared


def _index_mapping(value: object, pins: tuple[IndexedRelease, ...]) -> None:
    rows = _records(value if isinstance(value, list) else [value], "uv index source")
    mappings = set()
    for row in rows:
        if set(row) not in ({"index"}, {"index", "marker"}):
            raise ValueError("indexed release source permits only an index and optional marker")
        marker = str(Marker(string(row["marker"], "uv source marker"))) if "marker" in row else None
        mappings.add((string(row["index"], "uv source index"), marker))
    if len(mappings) != len(rows) or mappings != {(pin.index, pin.marker) for pin in pins}:
        raise ValueError("uv source index or marker differs from release policy")


def inspect_project(checkout: Path, project: DependencyProject, *, release: bool = True) -> DependencyGraph:
    """Reject non-registry declarations/locks before any native process or lookup."""
    checkout = checkout.resolve(strict=True)
    root = inside(checkout, project.directory).resolve(strict=True)
    owner = inspect_project(checkout, project.cargo_owner, release=release) if project.cargo_owner else None
    if owner is not None and (
        root == owner.root or not root.is_relative_to(owner.root) or root != checkout / project.directory or owner.root != checkout / owner.project.directory
    ):
        raise ValueError("Cargo helper and owner require distinct canonical paths inside the observed checkout")
    manifests = project_manifests(root, project.ecosystem)
    lock_path = root / ("uv.lock" if project.ecosystem == "python" else "Cargo.lock")
    owner_inputs = tuple(path for path, _ in owner.snapshot.files) if owner else ()
    snapshot = InputSnapshot.capture((checkout / POLICY_FILE, *manifests, lock_path, *configuration_paths(root, project.ecosystem), *owner_inputs))
    _check_configuration(root, project.ecosystem, snapshot)
    captured = dict(snapshot.files)

    def load_document(path: Path, context: str) -> dict[str, object]:
        payload = captured[path]
        if payload is None:
            raise FileNotFoundError(f"dependency input is missing: {path}")
        return table(tomllib.loads(payload.decode("utf-8")), context)

    documents = {path: load_document(path, "manifest") for path in manifests}
    owned: list[tuple[str, str, Path]] = []
    root_document = documents[root / ("pyproject.toml" if project.ecosystem == "python" else "Cargo.toml")]
    if owner is not None and (
        len(manifests) != 1 or "workspace" not in root_document or table(root_document.get("package"), "Cargo helper package").get("publish") is not False
    ):
        raise ValueError("cargo-owner is only supported for a standalone unpublished Cargo helper workspace")
    for relative in project.owned:
        path = inside(root, relative).resolve() / ("pyproject.toml" if project.ecosystem == "python" else "Cargo.toml")
        if path not in documents:
            raise ValueError("release-owned packages must be declared members of this workspace")
        data = table(documents[path].get("project" if project.ecosystem == "python" else "package"), "release-owned package")
        version = data.get("version")
        if project.ecosystem == "cargo" and inherits_workspace(version):
            version = table(table(root_document.get("workspace"), "workspace").get("package"), "workspace.package").get("version")
        name = package_name(project.ecosystem, string(data.get("name"), "owned package name"))
        pin = RegistryRelease(project.ecosystem, name, string(version, "owned package version"))
        if owned:
            private = data.get("publish") is False if project.ecosystem == "cargo" else uv_settings(documents[path]).get("package") is False
            if not private:
                raise ValueError(
                    "separately published workspace members require registry dependencies and upstream-first publication; only one published package is release-owned"
                )
        owned.append((name, pin.version, path.parent))
    if owner:
        owned.extend(owner.owned)
    if len({name for name, _, _ in owned}) != len(owned):
        raise ValueError("ambiguous release-owned package names")
    owned_paths = {path for _, _, path in owned}
    owned_names = {name for name, _, _ in owned}
    uses_owner = False
    declared_indexes: set[tuple[str, str]] = set()
    mapped_packages: set[str] = set()
    for manifest, document in documents.items():
        if project.ecosystem == "python":
            uv = uv_settings(document)
            if set(uv) & {"index-url", "extra-index-url", "find-links", "no-index", "dependency-metadata", "override-dependency-metadata"}:
                raise ValueError("Python release proof does not support implicit indexes or metadata overrides")
            declared_indexes.update(_index_declarations(uv, project))
            for requirement in _requirements(document):
                if requirement.url is not None and release:
                    raise ValueError("Python release dependency declarations cannot use direct URLs, Git or paths")
            source_names = set()
            for name, raw in table(uv.get("sources", {}), "uv sources").items():
                package = package_name("python", name)
                if package in source_names:
                    raise ValueError("ambiguous Python source aliases")
                source_names.add(package)
                pins = tuple(source for source in project.index_sources if source.package == package)
                if pins:
                    _index_mapping(raw, pins)
                    mapped_packages.add(package)
                elif release and not (package in owned_names and inherits_workspace(raw)):
                    raise ValueError("Python release source overrides must select release-owned workspace packages only")
        else:
            patches = table(document.get("patch", {}), "Cargo patches")
            if release and (document.get("replace") or any(table(value, "Cargo patch source") for value in patches.values())):
                raise ValueError("Cargo patch/replace overrides require removal and lock reconciliation before release proof")
            for name, dependency in _cargo_dependencies(document):
                if "registry" in dependency or "registry-index" in dependency:
                    raise ValueError("Cargo release proof supports only crates.io")
                if release and set(dependency) & {"git", "branch", "tag", "rev"}:
                    raise ValueError("Cargo Git dependencies are development-only, including git plus version fallbacks")
                if "path" in dependency and (release or owner):
                    relative = Path(string(dependency["path"], "Cargo dependency path"))
                    target = (manifest.parent / relative).resolve()
                    if target not in owned_paths:
                        raise ValueError("Cargo external path dependencies cannot become release-owned through a local path")
                    if owner and target == owner.root:
                        owner_name, _, _ = owner.owned[0]
                        parent_path = ("..",) * len(root.relative_to(owner.root).parts)
                        if relative.parts != parent_path or dependency.get("package", name) != owner_name:
                            raise ValueError("Cargo helper path must directly identify its declared enclosing owner package")
                        uses_owner = True
    if owner and not uses_owner:
        raise ValueError("Cargo helper must depend by path on its declared owner package")
    lock = load_document(lock_path, "dependency lock")
    if declared_indexes != {(s.index, s.url) for s in project.index_sources} or mapped_packages != {s.package for s in project.index_sources}:
        raise ValueError("release index source is missing its explicit uv index or package mapping")
    dependencies: list[LockedDependency] = []
    seen: set[tuple[str, str, str]] = set()
    helper_packages = {(name, version) for name, version, _ in owned} if owner else set()
    for item in _records(lock.get("package"), "locked packages"):
        name = package_name(project.ecosystem, string(item.get("name"), "locked name"))
        pins = tuple(pin for pin in project.index_sources if pin.package == name)
        version = exact_version(project.ecosystem, item.get("version"), local=bool(pins))
        source = item.get("source")
        if pins:
            source = {"registry": locked_index_url(source)}
        key = (name, version, repr(source))
        if key in seen:
            raise ValueError("duplicate locked package identity")
        seen.add(key)
        if project.ecosystem == "python":
            origin = table(source, "uv locked source")
            indexed = None
            if pins:
                index_pins = [pin for pin in pins if pin.url == origin["registry"] and pin.version == version]
                if len(index_pins) != 1:
                    raise ValueError("locked Python source or version differs from the authorized release index pin")
                indexed = index_pins[0]
                if len(pins) > 1:
                    markers = item.get("resolution-markers")
                    if (
                        indexed.marker is None
                        or not isinstance(markers, list)
                        or not equivalent_resolution_markers([string(value, "resolution marker") for value in markers], indexed.marker)
                    ):
                        raise ValueError("locked index variant differs from its authorized source marker")
            if set(origin) in ({"editable"}, {"virtual"}):
                relative = string(next(iter(origin.values())), "workspace path")
                candidate = inside(root, relative).resolve()
                if (name, version, candidate) not in owned:
                    raise ValueError("uv lock contains an external path or separately published workspace package")
                continue
            if origin == {"registry": PYPI} or indexed is not None:
                artifacts = tuple((a["url"], a["hash"][7:], a.get("size")) for a in locked_python_artifacts(item, index=indexed))
                dependencies.append(LockedPythonDependency(indexed or RegistryRelease("python", name, version), artifacts))
            elif not release and set(origin) == {"git"}:
                dependencies.append(LockedGitDependency(_git_source("python", name, string(origin["git"], "git source")), version))
            else:
                raise ValueError("every external Python dependency must resolve to PyPI for release")
        elif source == CRATES_IO:
            checksum = string(item.get("checksum"), "Cargo checksum")
            dependencies.append(LockedCargoDependency(RegistryRelease("cargo", name, version), checksum))
        elif source is None:
            if owner:
                if (name, version) not in helper_packages:
                    raise ValueError("Cargo helper lock package differs from the declared helper and owner identities")
                helper_packages.remove((name, version))
            else:
                members = [path for path, data in documents.items() if table(data.get("package", {}), "package").get("name") == name]
                if len(members) != 1:
                    raise ValueError("Cargo source-less lock package must be an unambiguous workspace member")
        elif not release and isinstance(source, str) and source.startswith("git+"):
            dependencies.append(LockedGitDependency(_git_source("cargo", name, source), version))
        else:
            raise ValueError("every external Cargo dependency must resolve to crates.io for release")
    if project.ecosystem == "python":
        for document in documents.values():
            for requirement in _requirements(document):
                name = canonicalize_name(requirement.name)
                if name in owned_names:
                    continue
                matches = [d for d in dependencies if d.source.package == name and requirement.specifier.contains(d.version, prereleases=True)]
                if not matches:
                    raise ValueError(
                        f"{name}: declaration/build requirement lacks a matching locked identity; include build dependencies in the universal lock"
                    )
    if helper_packages:
        raise ValueError("Cargo helper lock is missing the declared helper or owner package")
    if owner:
        owner.snapshot.verify()
    snapshot.verify()
    return DependencyGraph(project, root, snapshot, manifests, tuple(dependencies), tuple(owned), checkout)


def _resolve_cargo(*, cwd: Path, environment: dict[str, str], checkouts: tuple[Path, ...]) -> Path:
    """Check both a Cargo launcher and the executable a rustup proxy selects."""
    from research_repo_tools.process import ExecutableNotFoundError, resolve_executable, run_command

    def outside(executable: Path) -> Path:
        if any(_in_checkout(executable, root.resolve()) for root in checkouts):
            raise ValueError("Cargo executable must be outside dependency checkouts")
        return executable

    # Both native verification and candidate updates run outside the project.
    # Their cwd can introduce configuration absent from the project snapshot.
    _require_workspace_lock_env(environment)
    for _, config in _cargo_configuration(cwd, environment):
        if config is not None:
            _require_workspace_lock(config)
    cargo = outside(resolve_executable("cargo", cwd=cwd, env=environment))
    rustup = cargo.with_name("rustup" + cargo.suffix)
    if not rustup.is_file():
        try:
            rustup = resolve_executable("rustup", cwd=cwd, env=environment)
        except ExecutableNotFoundError as error:
            if environment.get("RUSTUP_TOOLCHAIN", "") or environment.get("RUSTUP_HOME", ""):
                raise ValueError("cannot verify the selected Rust toolchain without rustup") from error
            return cargo
    # Package managers can wrap Cargo and rustup in distinct launchers. Different
    # files or bytes do not prove that Cargo bypasses rustup's selected toolchain.
    rustup = outside(resolve_executable(rustup, cwd=cwd, env=environment))
    probe_env = ChainMap({"RUSTUP_AUTO_INSTALL": "0"}, environment)
    selected = Path(run_command(rustup, ["which", "cargo"], cwd=cwd, env=probe_env, timeout=30).stdout.strip())
    if not selected.is_absolute():
        raise ValueError("rustup must identify an absolute Cargo executable")
    outside(resolve_executable(selected, cwd=cwd, env=environment))
    return cargo


def check_native_graph(graph: DependencyGraph, *, sources: tuple[VerifiedSource, ...] = (), provider: SourceProvider | None = None) -> None:
    """Use uv/Cargo freshness semantics; never update a lock, fetch or build."""
    report("started", "native graph", graph=f"{graph.project.ecosystem}:{graph.project.directory}")
    graph.snapshot.verify()
    if graph.project.ecosystem == "python":
        from research_repo_tools.dependency_artifacts import python_environment_layout, verify_python_environment
        from research_repo_tools.dependency_interpreter import project_interpreter
        from research_repo_tools.dependency_provenance import _check_lock

        layout = python_environment_layout(graph)
        interpreter, tags = project_interpreter(graph, layout.configuration.files[0][1])
        _check_lock(graph.root, python=interpreter, checkout=graph.checkout)

        verify_python_environment(graph, sources=sources, target_tags=tags, layout=layout)
    else:
        from research_repo_tools.process import run_command

        environment = {key: value for key, value in os.environ.items() if not key.upper().startswith(("CARGO_", "RUST"))}
        environment["PATH"] = os.pathsep.join(p for p in os.get_exec_path() if Path(p).is_absolute() and not _in_checkout(Path(p), graph.checkout))
        environment["CARGO_HOME"] = str(_cargo_home(graph.root, os.environ))
        for key in ("RUSTUP_HOME", "RUSTUP_TOOLCHAIN"):
            if key in os.environ:
                environment[key] = os.environ[key]
        # Run rustup proxies outside the inert checkout, so rust-toolchain files
        # and local .cargo configuration cannot select a consumer executable.
        with tempfile.TemporaryDirectory(prefix="dependency-graph-") as directory:
            cwd = Path(directory)
            cargo = _resolve_cargo(cwd=cwd, environment=environment, checkouts=(graph.checkout,))
            manifest = graph.root / "Cargo.toml"
            try:
                result = run_command(
                    cargo,
                    ["metadata", "--manifest-path", str(manifest), "--format-version", "1", "--all-features", "--locked", "--offline"],
                    cwd=cwd,
                    env=environment,
                    timeout=120,
                )
            except subprocess.CalledProcessError as error:
                from research_repo_tools.process import format_exception_diagnostics

                remedy = "just release-cargo-fetch" if graph.root == graph.checkout else f'just release-cargo-fetch --manifest-path "{manifest}"'
                raise ValueError(
                    f"locked offline Cargo metadata failed for {manifest}: {format_exception_diagnostics(error)}. "
                    f"For an incomplete managed Cargo cache, run {remedy} and retry the same release candidate."
                ) from error
        metadata = table(_load_json(result.stdout.encode("utf-8"), "Cargo metadata"), "Cargo metadata")
        if Path(string(metadata.get("workspace_root"), "workspace root")).resolve() != graph.root:
            raise ValueError("dependency project must identify the complete Cargo workspace root")
        packages = _records(metadata.get("packages"), "Cargo packages")
        nodes = _records(table(metadata.get("resolve"), "Cargo resolution").get("nodes"), "Cargo nodes")
        by_id = {string(p.get("id"), "Cargo package id"): p for p in packages}
        edges = {string(n.get("id"), "Cargo node id"): n.get("dependencies") for n in nodes}
        if len(by_id) != len(packages) or len(edges) != len(nodes) or set(by_id) != set(edges):
            raise ValueError("Cargo resolved graph has missing or duplicate identities")
        roots = []
        for name, version, path in graph.owned:
            matches = [
                identity
                for identity, p in by_id.items()
                if p.get("name") == name
                and p.get("version") == version
                and p.get("source") is None
                and Path(string(p.get("manifest_path"), "Cargo manifest")).resolve() == path / "Cargo.toml"
            ]
            if len(matches) != 1:
                raise ValueError("Cargo graph differs from release-owned package identity")
            roots.extend(matches)
        visited: set[str] = set()
        while roots:
            identity = roots.pop()
            if identity in visited:
                continue
            if identity not in by_id:
                raise ValueError("Cargo graph references a missing package")
            visited.add(identity)
            package = by_id[identity]
            source = package.get("source")
            if source is None:
                if Path(string(package.get("manifest_path"), "Cargo manifest")).resolve().parent not in {p for _, _, p in graph.owned}:
                    raise ValueError("resolved Cargo dependency is an external path/workspace source")
            elif source != CRATES_IO:
                raise ValueError("resolved Cargo release graph contains a non-crates.io source")
            elif not any(d.source.package == package.get("name") and d.version == package.get("version") for d in graph.dependencies):
                raise ValueError("Cargo resolved package has no matching locked registry identity")
            dependencies = edges[identity]
            if not isinstance(dependencies, list) or any(not isinstance(item, str) for item in dependencies):
                raise ValueError("Cargo node requires dependency IDs")
            roots.extend(dependencies)
        from research_repo_tools.dependency_artifacts import verify_cargo_input

        inputs = []
        for identity in sorted(visited):
            package = by_id[identity]
            if package.get("source") is None:
                continue
            matches = [source for source in sources if source.source.package == package.get("name") and source.version == package.get("version")]
            if len(matches) != 1:
                raise ValueError("resolved Cargo input lacks unambiguous verified source evidence")
            inputs.append(verify_cargo_input(Path(string(package.get("manifest_path"), "Cargo manifest")).parent, matches[0], provider=provider))
        for observed in inputs:
            observed.verify()
            retain_guard(observed.verify, observed.digest)
    graph.snapshot.verify()


def verify_locked_artifacts(dependency: LockedDependency, verified: VerifiedSource) -> None:
    """Compare the evidence required by the selected native lock format."""
    match dependency:
        case LockedGitDependency():
            return
        case LockedPythonDependency():
            artifacts = {a.url: a for a in verified.artifacts}
            for url, digest, size in dependency.artifacts:
                artifact = artifacts.get(url)
                if artifact is None or not artifact.matches_lock(url, digest, size):
                    raise ValueError(f"{dependency.source.package}: locked Python artifact differs from published registry bytes")
                if isinstance(dependency.source, IndexedRelease) and artifact.filename != unquote(urlsplit(url).path.rsplit("/", 1)[-1]):
                    raise ValueError("locked wheel filename differs from the Simple index filename")
        case LockedCargoDependency():
            if len(verified.artifacts) != 1 or verified.artifacts[0].sha256 != dependency.checksum:
                raise ValueError("locked Cargo checksum differs from crates.io")
        case _:
            assert_never(dependency)


def verify_graph(graph: DependencyGraph, *, provider: SourceProvider | None = None, release: bool = True) -> tuple[VerifiedSource, ...]:
    """Bind every locked external source to eligible registry/commit evidence."""
    return _verify_graph(graph, provider=provider, release=release, sources={})


def _verify_graph(
    graph: DependencyGraph, *, provider: SourceProvider | None, release: bool, sources: dict[Source, VerifiedSource]
) -> tuple[VerifiedSource, ...]:
    """Private pass-owned reuse of verified sources; each graph checks its lock."""
    results = []
    scope = f"{graph.project.ecosystem}:{graph.project.directory}"
    report("started", "registry graph", graph=scope, total=len(graph.dependencies))
    for index, dependency in enumerate(graph.dependencies):
        verified = sources.get(dependency.source)
        if verified is None:
            verified = verify_source(dependency.source, provider=provider, release=release)
            sources[dependency.source] = verified
        if verified.version != dependency.version:
            raise ValueError("verified source version differs from the lock")
        verify_locked_artifacts(dependency, verified)
        results.append(verified)
        report("verified", "registry graph", graph=scope, checked=index + 1, total=len(graph.dependencies), detail=dependency.source.package)
    graph.snapshot.verify()
    return tuple(results)
