"""Compare native dependency inputs with the bytes of verified registry artifacts."""

import hashlib
import io
import os
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

from packaging.markers import Marker, UndefinedEnvironmentName
from packaging.tags import Tag

from research_repo_tools._archive_paths import ArchivePaths
from research_repo_tools._dependency_limits import NATIVE_INSTALLATION, NATIVE_WHEEL, RECEIPT_INSTALLATION, verification_budget
from research_repo_tools._dependency_observation import retain_guard
from research_repo_tools._venv_config import environment_scripts, environment_site_packages, isolated_configuration, matches_running_python
from research_repo_tools.dependency_policy import MAX_SNAPSHOT_FILE_BYTES, MAX_SNAPSHOT_FILES, InputSnapshot, _read_input
from research_repo_tools.dependency_progress import report
from research_repo_tools.dependency_sources import (
    HttpSourceProvider,
    IndexedRelease,
    RegistryRelease,
    SourceProvider,
    VerifiedSource,
    locked_index_url,
    locked_packages,
    locked_python_artifacts,
    matches_pypi_version,
    package_name,
    published_archive,
    table,
    verify_source,
)
from research_repo_tools.evidence import deterministic_json, sha256
lazy from research_repo_tools.dependency_graphs import DependencyGraph

CARGO_MAX_COMPRESSED_BYTES = 32 * 1024 * 1024
CARGO_MAX_EXPANDED_BYTES = 64 * 1024 * 1024


def _open_archive(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def verify_locked_archive(root: Path, package: str, version: str, path: Path) -> str:
    """Authenticate one retained archive against its native lock and public registry."""
    from research_repo_tools.dependency_graphs import CRATES_IO, PYPI

    if path.name.endswith(".crate"):
        kind = "crate"
    elif path.name.endswith(".whl"):
        kind = "wheel"
    elif path.name.endswith((".tar.gz", ".zip")):
        kind = "sdist"
    else:
        raise ValueError(f"{package}: expected a wheel, sdist or .crate filename")
    try:
        try:
            selected_file = path.lstat()
        except FileNotFoundError as error:
            raise ValueError("selected archive must be a regular file") from error
        if not stat.S_ISREG(selected_file.st_mode):
            raise ValueError("selected archive must be a regular file")
        source = RegistryRelease("cargo" if kind == "crate" else "python", package, version)
        lock = root / ("Cargo.lock" if kind == "crate" else "uv.lock")
        entries = [
            item
            for item in locked_packages(lock)
            if package_name(source.ecosystem, item["name"]) == source.package
            and (item.get("version") == version if kind == "crate" else matches_pypi_version(item.get("version"), version))
        ]
        if len(entries) != 1:
            raise ValueError(f"package/version is missing or ambiguous in {lock.name}")
        entry = entries[0]
        if entry.get("source") != (CRATES_IO if kind == "crate" else {"registry": PYPI}):
            raise ValueError(f"{lock.name} does not select the public registry for this package/version")
        if kind == "crate":
            artifact = published_archive(source, path.name)
            if entry.get("checksum") != artifact.sha256:
                raise ValueError("Cargo.lock checksum differs from crates.io SHA-256")
        else:
            selected = [item for item in locked_python_artifacts(entry) if unquote(urlsplit(item["url"]).path.rsplit("/", 1)[-1]) == path.name]
            if len(selected) != 1:
                raise ValueError("selected filename is missing or ambiguous in uv.lock")
            record = selected[0]
            artifact = published_archive(source, path.name)
            if not artifact.matches_lock(record["url"], record["hash"][7:], record.get("size")):
                raise ValueError("uv.lock URL, SHA-256 or size differs from PyPI")
        with open(path, "rb", opener=_open_archive) as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(selected_file, opened) or not os.path.samestat(path.lstat(), opened):
                raise ValueError("selected archive changed before verification")
            if opened.st_size != artifact.size:
                raise ValueError("archive byte size differs from the registry")
            if hashlib.file_digest(stream, "sha256").hexdigest() != artifact.sha256:
                raise ValueError("archive SHA-256 differs from the registry")
            finished = os.fstat(stream.fileno())
            if (
                not os.path.samestat(path.lstat(), finished)
                or finished.st_size != opened.st_size
                or finished.st_mtime_ns != opened.st_mtime_ns
                or finished.st_ctime_ns != opened.st_ctime_ns
            ):
                raise ValueError("selected archive changed during verification")
    except (ValueError, OSError) as error:
        raise ValueError(f"{package} {version} {kind} {path.name}: {error}") from error
    return artifact.sha256


def _legacy_uv_hooks(site: Path) -> InputSnapshot:
    """Recognize the exact uv 0.8.0 pair, never names or executable imports.

    https://github.com/astral-sh/uv/blob/0.8.0/crates/uv-virtualenv/src/_virtualenv.py
    uv writes both files byte-for-byte on every platform. Unknown versions must
    be recreated with the supported uv instead of receiving a blanket exemption.
    """
    snapshot = InputSnapshot.capture((site / "_virtualenv.py", site / "_virtualenv.pth"))
    module, hook = (content for _, content in snapshot.files)
    if module is None and hook is None:
        return snapshot
    if (
        module is None
        or hashlib.sha256(module).hexdigest() != "6cf30c56faf2a55228914dbbd17f8088ed371ebb08f5e7fa6fd931f913fcaf1d"
        or hook != b"import _virtualenv"
    ):
        raise ValueError("dependency environment contains unrecognized legacy uv startup hooks; recreate the environment")
    return snapshot


def verify_cargo_input(path: Path, verified: VerifiedSource, *, provider: SourceProvider | None = None) -> InputSnapshot:
    """Snapshot the extracted package at path after comparing it with the published .crate.

    Use the cached archive when its size and SHA-256 match the verified artifact.
    Otherwise fetch that artifact through the provider before checking the extracted files.
    """
    try:
        return _cargo_input(path, verified, provider=provider)
    except tarfile.TarError as error:
        raise ValueError("Cargo dependency archive is malformed") from error


def _cargo_input(path: Path, verified: VerifiedSource, *, provider: SourceProvider | None) -> InputSnapshot:
    """Verify used extracted crate files against the exact published .crate."""
    (artifact,) = verified.artifacts
    prefix = f"{verified.source.package}-{verified.version}"
    if artifact.size is None or artifact.size > CARGO_MAX_COMPRESSED_BYTES:
        raise ValueError(f"{prefix}: Cargo archive exceeds the {CARGO_MAX_COMPRESSED_BYTES}-byte compressed limit")
    # Cargo uses the same registry directory name under src and cache. The
    # layout can change, so treat it as a hint and authenticate either source.
    source = path.parent.parent
    payload = None
    if source.name == "src" and source.parent.name == "registry" and path.name == prefix:
        cached = source.parent / "cache" / path.parent.name / artifact.filename
        try:
            payload = _read_input(cached, artifact.size)
        except OSError, ValueError:
            pass
    if payload is None or len(payload) != artifact.size or hashlib.sha256(payload).hexdigest() != artifact.sha256:
        if provider is None:
            provider = HttpSourceProvider()
        payload = provider.read(artifact.url)
        if len(payload) != artifact.size or hashlib.sha256(payload).hexdigest() != artifact.sha256:
            raise ValueError("Cargo dependency archive bytes differ from crates.io and the lock")
    expected: set[str] = set()
    observed: list[tuple[Path, bytes]] = []
    paths = ArchivePaths()
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        total = 0
        for index, member in enumerate(archive):
            if index >= MAX_SNAPSHOT_FILES:
                raise ValueError(f"{prefix}: Cargo archive exceeds the {MAX_SNAPSHOT_FILES}-member limit")
            if member.size < 0:
                raise ValueError(f"{prefix}: Cargo archive has a negative member size")
            if member.size > MAX_SNAPSHOT_FILE_BYTES:
                raise ValueError(f"{prefix}: Cargo archive exceeds the {MAX_SNAPSHOT_FILE_BYTES}-byte per-member limit")
            total += member.size
            if total > CARGO_MAX_EXPANDED_BYTES:
                raise ValueError(f"{prefix}: Cargo archive exceeds the {CARGO_MAX_EXPANDED_BYTES}-byte expanded limit")
            pure = paths.add(member.name, directory=member.isdir())
            if pure.is_absolute() or ".." in pure.parts or "\\" in member.name or not pure.parts or pure.parts[0] != prefix:
                raise ValueError("Cargo archive has unsafe paths")
            if member.isdir():
                continue
            relative = PurePosixPath(*pure.parts[1:]).as_posix()
            if not member.isfile() or relative in expected:
                raise ValueError("Cargo archive has links or duplicate members")
            expected.add(relative)
            target = path / relative
            if not target.resolve().is_relative_to(path.resolve()) or target.is_symlink():
                raise ValueError(f"{prefix}: Cargo dependency cache contains unsafe links at {target}; restore this locked crate's cache entry")
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError("Cargo archive member cannot be read")
            with stream:
                content = stream.read()
            if not target.is_file():
                raise ValueError(f"{prefix}: missing Cargo cache input {target}; fetch this locked crate into the selected Cargo cache and retry")
            if target.read_bytes() != content:
                raise ValueError(f"{prefix}: Cargo dependency cache differs from published bytes at {target}; restore this locked crate's cache entry")
            observed.append((target, content))

    # Cargo creates these bookkeeping files after extraction. Every compilable
    # input must be present in the published archive, not merely its checksum map.
    def inventory_unchanged() -> None:
        actual: set[str] = set()
        for index, item in enumerate(path.rglob("*")):
            if item.is_symlink() or item.is_junction() or index >= 20000:
                raise ValueError(f"Cargo dependency cache has links or exceeds file limits at {path}; restore this locked crate's cache entry")
            if item.is_file():
                actual.add(item.relative_to(path).as_posix())
        if actual - expected - {".cargo-ok", ".cargo-checksum.json"}:
            raise ValueError(f"Cargo dependency cache contains unpublished files at {path}; restore this locked crate's cache entry")

    inventory_unchanged()
    environment = InputSnapshot.capture(()).environment
    snapshot = InputSnapshot(tuple(observed), environment)
    snapshot.verify()
    retain_guard(inventory_unchanged, sha256(deterministic_json({"path": str(path), "files": sorted(expected)})))
    return snapshot


@dataclass(frozen=True, slots=True)
class PythonEnvironment:
    """A project environment directory, its site-package locations and the captured pyvenv.cfg state."""

    directory: Path
    sites: tuple[Path, ...]
    configuration: InputSnapshot


def python_environment_layout(graph: DependencyGraph) -> PythonEnvironment:
    """Inspect the project environment before querying a registry.

    Use UV_PROJECT_ENVIRONMENT or the project's .venv. Return an empty site
    inventory if the environment is absent. An existing environment must be
    inside the project and have an isolated pyvenv.cfg.
    """
    environment = graph.root / os.environ.get("UV_PROJECT_ENVIRONMENT", ".venv")
    if environment.is_symlink() or environment.is_junction() or not environment.resolve().is_relative_to(graph.root):
        raise ValueError("dependency environment must be contained in the observed project")
    configuration_path = environment / "pyvenv.cfg"
    snapshot = InputSnapshot.capture((configuration_path,))
    if not environment.exists():
        return PythonEnvironment(environment, (), snapshot)
    configuration = snapshot.files[0][1]
    if configuration is None:
        raise ValueError(f"dependency environment lacks {configuration_path}; recreate this environment from its declared lock")
    isolated_configuration(configuration.decode("utf-8"))
    return PythonEnvironment(environment, (environment_site_packages(environment),), snapshot)


def _active_indexes(pins: tuple[IndexedRelease, ...]) -> dict[str, IndexedRelease]:
    """Select one authorized source per installed package for the verified native interpreter."""
    active: dict[str, IndexedRelease] = {}
    for pin in pins:
        try:
            if pin.marker is not None and not Marker(pin.marker).evaluate(context="requirement"):
                continue
        except UndefinedEnvironmentName as error:
            raise ValueError(f"{pin.package}: index source marker must depend only on interpreter or platform fields") from error
        if pin.package in active:
            raise ValueError(f"{pin.package}: multiple index sources are active for the target interpreter")
        active[pin.package] = pin
    if missing := {pin.package for pin in pins} - active.keys():
        raise ValueError(f"no index source is active for installed packages on the target interpreter: {', '.join(sorted(missing))}")
    return active


@verification_budget()
def verify_python_environment(
    graph: DependencyGraph,
    *,
    build_directory: Path | None = None,
    sources: tuple[VerifiedSource, ...] = (),
    target_tags: frozenset[Tag] | None = None,
    layout: PythonEnvironment | None = None,
) -> None:
    """Inspect existing site-packages statically; never import consumer packages.

    Universal locks prove all target/extra variants. For distributions actually
    present in the normal environment, also require published wheel byte identity.
    An absent environment belongs to acquisition, whose native installer must
    consume the same checked lock before downstream validation.
    """
    from research_repo_tools._dependency_probe import distribution_inventory, inspect_distribution, site_entries
    from research_repo_tools.dependency_build_receipts import MAX_WHEEL_BYTES, verify_build_receipt
    from research_repo_tools.dependency_builds import locked_sdist
    from research_repo_tools.dependency_policy import load_policy
    from research_repo_tools.dependency_provenance import _check_installation, _NoMatchingWheel, _published_wheel, verify_wheel_payload

    layout = layout or python_environment_layout(graph)
    sites = layout.sites
    environment_snapshot = layout.configuration
    inventory = distribution_inventory(sites) if sites else {}
    pins = tuple(pin for pin in graph.project.index_sources if pin.package in inventory)
    conditional = any(pin.marker is not None for pin in pins)

    def layout_unchanged() -> None:
        environment_snapshot.verify()
        if python_environment_layout(graph) != layout:
            raise ValueError("dependency environment layout changed during verification")
        if conditional:
            configuration = environment_snapshot.files[0][1]
            if configuration is None or not matches_running_python(isolated_configuration(configuration.decode("utf-8")), require_base=True):
                raise ValueError("conditional index sources require the target environment's base Python interpreter; run the verifier with that interpreter")

    layout_unchanged()
    retain_guard(layout_unchanged, environment_snapshot.digest)
    if not sites:
        return
    from packaging.utils import canonicalize_name

    installed = set(inventory)
    owned = {name for name, _, _ in graph.owned}
    unexpected = set(installed) - owned - {dependency.source.package for dependency in graph.dependencies}
    if unexpected:
        raise ValueError(f"dependency environment {sites[0]} contains unlocked distributions: {', '.join(sorted(unexpected))}; sync the declared lock")
    records = {name: dist.records for name, dist in inventory.items()}
    roots = {record.parts[0] for paths in records.values() for record in paths if ".." not in record.parts}
    shared_files = frozenset(record.as_posix() for name in installed - owned for record in inventory[name].records if ".." not in record.parts)
    legacy = _legacy_uv_hooks(sites[0])
    recognized = {path.name for path, content in legacy.files if content is not None}
    unexpected_files = {entry.name for entry in site_entries(sites[0])} - roots - {"__pycache__"} - recognized
    if unexpected_files:
        raise ValueError(
            f"dependency environment contains unpublished files or startup hooks at {sites[0]}: {', '.join(sorted(unexpected_files))}; repair this environment"
        )
    import tomllib

    locked = tomllib.loads((graph.root / "uv.lock").read_text(encoding="utf-8"))["package"]
    policy = load_policy(graph.checkout) if graph.root == graph.checkout else None
    builds = policy.source_builds if policy is not None else None
    verified_sources = {source.source: source for source in sources}
    active_indexes = _active_indexes(pins)
    observations = []
    source_wheels = []
    relocated_checks = []
    scripts = environment_scripts(layout.directory)
    scope = f"python:{graph.project.directory}"
    report("started", "installed bytes", graph=scope, total=len(installed - owned))
    for index, name in enumerate(sorted(set(installed) - owned)):
        report("started", "installed bytes", graph=scope, checked=index, total=len(installed - owned), detail=name)
        # Only another independently verified distribution may account for a
        # shared namespace file missing from this wheel.
        installed_limit = RECEIPT_INSTALLATION if builds is not None and name in builds.packages else NATIVE_INSTALLATION
        observed = inspect_distribution(inventory[name], limit=installed_limit, shared_files=shared_files)
        matches = [item for item in locked if canonicalize_name(item["name"]) == name and item["version"] == observed.get("version")]
        selected = active_indexes.get(name)
        if selected is not None:
            matches = [item for item in matches if item["version"] == selected.version and locked_index_url(item["source"]) == selected.url]
        if len(matches) != 1 or observed.get("direct_url") is not None:
            raise ValueError("installed dependency differs from the registry lock or has development provenance")
        _check_installation(observed, name, matches[0]["version"])
        if builds is not None and name in builds.packages:
            version, source = locked_sdist(graph, name, sources=sources)
            receipt = verify_build_receipt(graph.root, name, version, source, directory=build_directory)
            verify_wheel_payload(name, receipt.payload, observed, scripts=scripts, limit=MAX_WHEEL_BYTES)
            source_wheels.append((name, version, source, observed))
        else:
            version = matches[0]["version"]
            proof = verified_sources.get(selected or RegistryRelease("python", name, version))
            if selected is not None and proof is None:
                proof = verify_source(selected, release=True)
            try:
                _published_wheel(
                    name,
                    version,
                    table(matches[0], "locked package"),
                    (observed,),
                    limits=NATIVE_WHEEL,
                    scripts=scripts,
                    verified=proof,
                    relocated_checks=relocated_checks,
                    target_tags=target_tags,
                )
            except _NoMatchingWheel as error:
                raise ValueError(f"{scope}: {error}") from error
        observations.append((name, observed))
        report("verified", "installed bytes", graph=scope, checked=index + 1, total=len(installed - owned), detail=name)
    # Discover identities again; a retained inventory must not hide additions,
    # removals or duplicate distributions introduced during verification.

    def unchanged() -> None:
        current = distribution_inventory(tuple(sites))
        if current.keys() != installed or any(dist.records != records[name] for name, dist in current.items()):
            raise ValueError("installed dependency inventory changed during verification")
        if {entry.name for entry in site_entries(sites[0])} - roots - {"__pycache__"} - recognized:
            raise ValueError(f"dependency environment contains unpublished files or startup hooks at {sites[0]}")
        for name, observed in observations:
            installed_limit = RECEIPT_INSTALLATION if builds is not None and name in builds.packages else NATIVE_INSTALLATION
            if inspect_distribution(current[name], limit=installed_limit, shared_files=shared_files) != observed:
                raise ValueError(f"installed dependency changed during verification: {name}")
        legacy.verify()
        for check in relocated_checks:
            check()
        for name, version, source, observed in source_wheels:
            receipt = verify_build_receipt(graph.root, name, version, source, directory=build_directory)
            verify_wheel_payload(name, receipt.payload, observed, scripts=scripts, limit=MAX_WHEEL_BYTES)

    unchanged()
    layout_unchanged()
    retain_guard(unchanged, sha256(deterministic_json({"observations": observations, "inventory": sorted(inventory), "roots": sorted(roots)})))
    report("completed", "installed bytes", graph=scope, checked=len(observations), total=len(installed - owned))
