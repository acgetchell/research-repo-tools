"""Exact development sources and published upstream tooling at release boundaries.

Development Git identity is offline. Release proof uses PyPI's exact-version
inventory, locked artifact hashes and the bytes of a matching published wheel.
Neither operation resolves, installs, changes pins, or mutates the checkout.
"""

import http.client
import io
import os
import posixpath
import re
import subprocess
import sys
import sysconfig
import tempfile
import time
import tomllib
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from email.parser import Parser
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, cast
from urllib.parse import parse_qs, unquote, urlsplit

from packaging.requirements import Requirement
from packaging.tags import Tag, sys_tags
from packaging.utils import canonicalize_name
from packaging.version import Version

from research_repo_tools._archive_paths import ArchivePaths
from research_repo_tools._dependency_limits import (
    ARCHIVE_SECONDS,
    MAX_INSTALLED_BYTES,
    WheelLimits,
    buffered_limits,
    check_limit,
    count_work,
    verification_budget,
)
from research_repo_tools._dependency_observation import retain_guard
from research_repo_tools._dependency_probe import inspect_selected_installations
from research_repo_tools._git_checkout import _in_checkout
from research_repo_tools._venv_config import environment_site_packages, isolated_configuration
from research_repo_tools._wheel_archive import check_deadline, member_digest, open_wheel
from research_repo_tools._wheel_tags import bounded_wheel_filename, wheel_tags
from research_repo_tools.dependency_progress import DependencyProgress, report, reporting
from research_repo_tools.dependency_sources import (
    IndexedRelease,
    RegistryRelease,
    VerifiedSource,
    locked_index_url,
    locked_packages,
    locked_python_artifacts,
    matches_pypi_version,
)
from research_repo_tools.evidence import _load_json, deterministic_json, sha256
from research_repo_tools.path_identity import PathObservationError, _regular_file_digest
from research_repo_tools.release_policy import dependency_names

__all__ = ["DependencyIdentity", "check_development_dependency", "check_release_dependencies"]

PACKAGE = "research-repo-tools"
INDEX = "https://pypi.org/simple"
RECOVERY = (
    "Publish the supplying upstream version; replace development source overrides with its exact published pin; "
    "reconcile normal and isolated runtime pins, resolve and sync uv.lock, then revalidate. "
    "Changed dependency or harness inputs invalidate prior acquisition/checkpoint/candidate evidence."
)


@dataclass(frozen=True, slots=True)
class DependencyIdentity:
    """Verified selected dependency; a Git revision never claims publication."""

    name: str
    version: str
    source: str
    revision: str | None = None


class _NoMatchingWheel(ValueError):
    """The lock has no published wheel with the installed tags."""


def _table(value: object, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{context} must be a table")
    return value


def _uv(document: dict[str, Any]) -> dict[str, Any]:
    return _table(_table(document.get("tool", {}), "tool").get("uv", {}), "tool.uv")


def _source(document: dict[str, Any], name: str) -> object:
    matches = [value for key, value in _table(_uv(document).get("sources", {}), "tool.uv.sources").items() if canonicalize_name(key) == name]
    if len(matches) > 1:
        raise ValueError(f"{name}: ambiguous source aliases")
    return matches[0] if matches else None


def _git(source: object) -> tuple[str, str]:
    if not isinstance(source, dict) or set(source) != {"git", "rev"}:
        raise ValueError("development source requires one Git URL and full commit rev; branches, paths, workspaces and conditional sources are unsupported")
    url, revision = source["git"], source["rev"]
    if not isinstance(url, str) or not isinstance(revision, str) or re.fullmatch(r"[0-9a-f]{40}", revision) is None:
        raise ValueError("development Git rev must be a full lowercase 40-character commit")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname in (None, "")
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "\\" in url
        or any(character.isspace() or ord(character) < 32 for character in url)
    ):
        raise ValueError("development Git source must be an uncredentialed HTTPS repository URL")
    return url, revision


def validate_development_source(document: dict[str, Any], name: str = PACKAGE) -> None:
    """Validate the declared source before adoption without requiring a new lock."""
    source = _source(document, name)
    if source is not None:
        _git(source)


def validate_git_reference(reference: str) -> None:
    """Require a fixed commit when uv interprets a direct requirement as a Git repository."""
    if "${" in reference:
        raise ValueError("direct requirement URLs must be literal so their source can be verified before resolution")
    parsed = urlsplit(reference)
    # uv recognizes a .git suffix after URL path normalization, including encoded dot segments.
    path = posixpath.normpath(re.sub("(?i)%2e", ".", parsed.path.replace("\\", "/")))
    if not (parsed.scheme.startswith("git+") or parsed.scheme == "git" or path.lower().endswith(".git")):
        return
    repository, separator, revision = parsed.path.rpartition("@")
    if parsed.scheme != "git+https" or not separator or not repository.rstrip("/") or "@" in repository:
        raise ValueError("direct Git requirements need a git+https repository URL with a full lowercase 40-character commit")
    remote = parsed._replace(scheme="https", path=repository, fragment="").geturl()
    _git({"git": remote, "rev": revision})


def _requirements(document: dict[str, Any], name: str) -> tuple[Requirement, ...]:
    project = _table(document.get("project", {}), "project")
    groups = _table(document.get("dependency-groups", {}), "dependency-groups")
    optional = _table(project.get("optional-dependencies", {}), "project.optional-dependencies")
    arrays = [project.get("dependencies", []), *groups.values(), *optional.values()]
    selected = []
    for entries in arrays:
        if not isinstance(entries, list):
            raise ValueError("dependency declarations must be arrays")
        for raw in entries:
            if isinstance(raw, dict) and set(raw) == {"include-group"}:
                continue
            if not isinstance(raw, str):
                raise ValueError("dependency declarations must contain requirements or group includes")
            item = Requirement(raw)
            if canonicalize_name(item.name) == name:
                specs = list(item.specifier)
                if item.url is not None or item.marker or len(specs) != 1 or specs[0].operator != "==" or "*" in specs[0].version:
                    raise ValueError(f"{name}: requires unmarked exact ==version declarations")
                selected.append(item)
    if not selected or len({item.specifier for item in selected}) != 1:
        raise ValueError(f"{name}: missing or inconsistent exact dependency declarations")
    for key in ("constraint-dependencies", "override-dependencies", "build-constraint-dependencies"):
        entries = _uv(document).get(key, [])
        if not isinstance(entries, list) or any(not isinstance(raw, str) for raw in entries):
            raise ValueError(f"tool.uv.{key} must be requirements")
        if any(canonicalize_name(Requirement(raw).name) == name for raw in entries):
            raise ValueError(f"{name}: competing tool.uv.{key} is unsupported")
    return tuple(selected)


def _locked(root: Path, name: str, version: str) -> dict[str, Any]:
    packages = locked_packages(root / "uv.lock")
    selected = [item for item in packages if canonicalize_name(item["name"]) == name]
    if len(selected) != 1 or not matches_pypi_version(selected[0].get("version"), version):
        raise ValueError(f"{name}: uv.lock has missing, ambiguous or stale identity")
    return selected[0]


def _installations(root: Path, limits: dict[str, int]) -> dict[str, tuple[dict[str, Any], ...]]:
    controller = inspect_selected_installations(limits)
    normal = None
    if PACKAGE in controller:
        location = controller[PACKAGE].get("location")
        if not isinstance(location, str) or not Path(__file__).samefile(Path(location) / "research_repo_tools" / "dependency_provenance.py"):
            raise ValueError(f"{PACKAGE}: executing checker does not belong to the observed installed distribution; remove source import overrides")
    environment = root / os.environ.get("UV_PROJECT_ENVIRONMENT", ".venv")
    if environment.exists():
        python = environment / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        if not python.is_file():
            raise ValueError("normal .venv interpreter is missing; sync the declared lock")
        if not environment.samefile(sys.prefix):
            # Static metadata paths only: -I still executes .pth/sitecustomize,
            # and even -S cannot make a checkout-owned executable trustworthy.
            configuration = (environment / "pyvenv.cfg").read_text(encoding="utf-8")
            isolated_configuration(configuration)
            normal = inspect_selected_installations(limits, paths=(environment_site_packages(environment),))
    return {name: (observed,) if normal is None else (observed, normal[name]) for name, observed in controller.items()}


def _check_installation(observed: dict[str, Any], name: str, version: str) -> None:
    if observed.get("name") != name or not matches_pypi_version(observed.get("version"), version):
        raise ValueError(f"{name}: installed or isolated runtime version differs from its declared and locked pin")


def _check_lock(root: Path, *, python: str = sys.executable, checkout: Path | None = None) -> None:
    """Check uv lock freshness offline using an external executable and a separate project environment."""
    from research_repo_tools.process import ExecutableNotFoundError, resolve_executable, run_command

    if os.environ.get("UV_CONFIG_FILE", "") or os.environ.get("UV_NO_CONFIG", "").lower() not in {"", "0", "false"}:
        raise ValueError("published dependency proof requires the observed project's uv configuration")
    checkout = (checkout or root).resolve()
    environment = {key: value for key, value in os.environ.items() if key.upper() not in {"PATH", "UV_FROZEN"}}
    environment["PATH"] = os.pathsep.join(entry for entry in os.get_exec_path() if Path(entry).is_absolute() and not _in_checkout(Path(entry), checkout))
    try:
        uv = resolve_executable("uv", cwd=root, env=environment)
    except ExecutableNotFoundError as error:
        raise ValueError("release dependency verification requires uv outside the observed checkout") from error
    if _in_checkout(uv, checkout):
        raise ValueError("release dependency verification requires uv outside the observed checkout")
    with tempfile.TemporaryDirectory(prefix="release-dependency-lock-") as directory:
        # uv inspects an existing project interpreter even with --python. Never
        # execute that consumer-owned binary or its startup hooks during proof.
        environment["UV_PROJECT_ENVIRONMENT"] = str(Path(directory) / "uncreated")
        run_command(
            uv,
            [
                "lock",
                "--check",
                "--offline",
                "--no-cache",
                "--no-python-downloads",
                "--no-build",
                "--python",
                python,
                "--directory",
                str(root.resolve()),
                "--project",
                str(root.resolve()),
            ],
            cwd=root,
            env=environment,
            timeout=60,
        )


def check_development_dependency(root: Path, name: str = PACKAGE, *, document: dict[str, Any] | None = None) -> DependencyIdentity | None:
    """Verify an opted-in exact Git source against lock and executing/normal installs.

    Registry-only development retains its existing baseline/tool checks. Strong
    published-byte proof is deliberately reserved for the release boundary.
    """
    document = document if document is not None else tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    name = canonicalize_name(name, validate=True)
    source = _source(document, name)
    if source is None:
        return None
    url, revision = _git(source)
    requirements = _requirements(document, name)
    version = next(iter(requirements[0].specifier)).version
    locked = _locked(root, name, version)
    lock_source = _table(locked.get("source"), "locked source")
    git = lock_source.get("git")
    if set(lock_source) != {"git"} or not isinstance(git, str):
        raise ValueError(f"{name}: uv.lock source differs from the development Git pin")
    parsed = urlsplit(git)
    if (
        parsed._replace(query="", fragment="").geturl() != url
        or parse_qs(parsed.query, keep_blank_values=True) != {"rev": [revision]}
        or parsed.fragment != revision
    ):
        raise ValueError(f"{name}: locked Git URL, requested revision and commit must match the exact development pin")
    for observed in _installations(root, {name: MAX_INSTALLED_BYTES})[name]:
        _check_installation(observed, name, version)
        direct = observed.get("direct_url")
        if not isinstance(direct, str):
            raise ValueError(f"{name}: Git installation requires direct_url.json provenance")
        origin = _table(_load_json(direct.encode("utf-8"), "direct_url.json"), "direct_url.json")
        vcs = origin.get("vcs_info")
        if (
            set(origin) != {"url", "vcs_info"}
            or origin.get("url") != url
            or not isinstance(vcs, dict)
            or vcs.get("vcs") != "git"
            or vcs.get("commit_id") != revision
            or vcs.get("requested_revision") != revision
            or set(vcs) != {"vcs", "commit_id", "requested_revision"}
        ):
            raise ValueError(f"{name}: installed or isolated Git provenance differs from the exact declaration and lock")
    return DependencyIdentity(name, locked["version"], url, revision)


def _pypi_inventory(name: str, version: str) -> dict[str, tuple[object, object, int]]:
    from research_repo_tools import registry

    data = registry._json(f"https://pypi.org/pypi/{name}/{version}/json")
    data = _table(data, "PyPI exact-version response")
    info = _table(data.get("info"), "PyPI identity")
    if not isinstance(info.get("name"), str) or canonicalize_name(info["name"]) != name or not matches_pypi_version(info.get("version"), version):
        raise ValueError(f"{name}: published identity differs")
    uploads = data.get("urls")
    if not isinstance(uploads, list) or not uploads or any(not isinstance(item, dict) for item in uploads):
        raise ValueError(f"{name}: missing or malformed registry artifacts")
    by_url = {}
    for item in uploads:
        url = item.get("url")
        if not isinstance(url, str) or url in by_url:
            raise ValueError(f"{name}: ambiguous published artifacts")
        by_url[url] = item
    return {
        url: (item.get("filename"), item["digests"].get("sha256"), item["size"])
        for url, item in by_url.items()
        if item.get("yanked") is False and type(item.get("size")) is int and isinstance(item.get("digests"), dict)
    }


def _published_wheel(
    name: str,
    version: str,
    locked: dict[str, Any],
    installed: tuple[dict[str, Any], ...],
    *,
    limits: WheelLimits = buffered_limits(MAX_INSTALLED_BYTES),
    scripts: Path | None = None,
    verified: VerifiedSource | None = None,
    target_tags: frozenset[Tag] | None = None,
    relocated_checks: list[Callable[[], None]] | None = None,
) -> None:
    """Match installed files to a locked and verified registry wheel for the package."""
    from research_repo_tools import registry

    index = verified.source if verified is not None and isinstance(verified.source, IndexedRelease) else None
    if index is not None and locked_index_url(locked.get("source")) != index.url:
        raise ValueError(f"{name}: verified index source differs from the lock")
    artifacts = locked_python_artifacts(locked, index=index)
    if verified is None:
        by_url = _pypi_inventory(name, version)
    else:
        if (verified.source.ecosystem, verified.source.package, verified.version) != ("python", name, version) or not isinstance(
            verified.source, RegistryRelease
        ):
            raise ValueError(f"{name}: verified source differs from the locked Python identity")
        by_url = {artifact.url: (artifact.filename, artifact.sha256, artifact.size) for artifact in verified.artifacts}
    for artifact in artifacts:
        upload = by_url.get(artifact["url"])
        if (
            upload is None
            or upload[0] != unquote(urlsplit(artifact["url"]).path.rsplit("/", 1)[-1])
            or upload[1] != artifact["hash"][7:]
            or (artifact.get("size") is not None and upload[2] not in (None, artifact["size"]))
        ):
            registry_name = index.index if index is not None else "PyPI"
            raise ValueError(f"{name}: locked artifact is missing, yanked or differs from {registry_name}")
    matches: dict[tuple[str, str, int | None], list[dict[str, Any]]] = {}
    for observed in installed:
        wheel = observed.get("wheel")
        if not isinstance(wheel, str):
            raise ValueError(f"{name}: installed WHEEL provenance is missing")
        tags = wheel_tags(name, Parser().parsestr(wheel, headersonly=True).get_all("Tag", []))
        if not tags.intersection(sys_tags() if target_tags is None else target_tags):
            raise ValueError(f"{name}: installed wheel tags are incompatible with the verifying Python/platform")
        candidates = []
        for artifact in locked.get("wheels", []):
            filename = by_url[artifact["url"]][0]
            if not isinstance(filename, str):
                raise ValueError("published wheel filename is missing")
            parsed_name, parsed_version, _, parsed_tags = bounded_wheel_filename(filename)
            if parsed_name == name and parsed_version == Version(version) and parsed_tags == tags:
                candidates.append(artifact)
        if not candidates:
            raise _NoMatchingWheel(f"{name}: installed wheel needs exactly one matching locked published artifact or a configured sdist build receipt")
        if len(candidates) > 1:
            raise ValueError(f"{name}: expected exactly one matching locked published wheel, found {len(candidates)}")
        artifact = candidates[0]
        size = artifact.get("size", by_url[artifact["url"]][2])
        key = (registry.pypi_destination(artifact["url"]), artifact["hash"][7:], size)
        matches.setdefault(key, []).append(observed)

    from research_repo_tools._registry_requests import download_wheel

    for (url, digest, size), observations in matches.items():
        # On Windows TemporaryFile delegates binary I/O through a named-file
        # wrapper. Keep the same handle open until all installations are checked.
        with tempfile.TemporaryFile("w+b") as temporary:
            stream = cast(BinaryIO, temporary)
            download_wheel(
                url,
                stream,
                package=name,
                size=size,
                digest=digest,
                limit=limits.download_bytes,
                custom_index=index is not None,
                timeout_seconds=limits.download_seconds,
            )
            for observed in observations:
                _verify_wheel_stream(name, stream, observed, scripts=scripts, limits=limits, relocated_checks=relocated_checks)


@dataclass(frozen=True, slots=True)
class _RelocatedWheelPath:
    package: str
    prefix: Path
    target: Path
    relative: Path

    def verify(self, size: int, digest: str, *, deadline: float | None = None) -> None:
        """Use the archive deadline initially and a fresh budget for a retained observation."""
        if deadline is None:
            deadline = time.monotonic() + ARCHIVE_SECONDS
        check_time = partial(check_deadline, self.package, deadline)
        check_time()
        failure = f"{self.package}: installed script differs from the authenticated wheel: {self.target.name}"
        count_work(self.package, entries=1, content_bytes=size)
        try:
            # Resolve in-prefix directory aliases while observing the leaf without following links.
            if self.target.parent.resolve() / self.target.name != self.prefix / self.relative:
                raise ValueError(failure)
            actual = _regular_file_digest(self.prefix, self.relative, size, before_read=check_time)
            if self.target.parent.resolve() / self.target.name != self.prefix / self.relative:
                raise ValueError(failure)
        except (OSError, PathObservationError) as error:
            raise ValueError(failure) from error
        check_time()
        if actual != digest:
            raise ValueError(failure)


def verify_wheel_payload(
    name: str,
    payload: bytes,
    observed: dict[str, Any],
    *,
    scripts: Path | None = None,
    limit: int = 32 * 1024 * 1024,
    relocated_checks: list[Callable[[], None]] | None = None,
) -> None:
    """Compare installed bytes with the authenticated wheel and optionally retain checks for relocated files."""
    limits = buffered_limits(limit)
    check_limit(name, "wheel.download_bytes", len(payload), limits.download_bytes)
    with io.BytesIO(payload) as stream:
        _verify_wheel_stream(name, stream, observed, scripts=scripts, limits=limits, relocated_checks=relocated_checks)


def _verify_wheel_stream(
    name: str, stream: BinaryIO, observed: dict[str, Any], *, scripts: Path | None, limits: WheelLimits, relocated_checks: list[Callable[[], None]] | None
) -> None:
    files = _table(observed.get("files"), "installed file hashes")
    deadline = time.monotonic() + ARCHIVE_SECONDS
    with open_wheel(name, stream, limits, deadline=deadline) as archive:
        members = archive.infolist()
        count_work(name, content_bytes=sum(member.file_size for member in members))
        names = [member.orig_filename for member in members]
        if len(set(names)) != len(names):
            raise ValueError("published dependency wheel has duplicate members")
        metadata = [item for item in names if len(PurePosixPath(item).parts) == 2 and item.endswith(".dist-info/METADATA")]
        if len(metadata) != 1:
            raise ValueError("published dependency wheel metadata is missing or ambiguous")
        info = PurePosixPath(metadata[0]).parent
        if observed.get("metadata_root", info.name) != info.name:
            raise ValueError(f"{name}: installed metadata directory differs from the published wheel")
        if not {str(info / "WHEEL"), str(info / "RECORD")}.issubset(names):
            raise ValueError("published dependency wheel metadata is missing or ambiguous")
        data_prefix = info.name.removesuffix(".dist-info") + ".data"
        installer_files = {str(info / leaf) for leaf in ("INSTALLER", "REQUESTED", "uv_cache.json")}
        generated_records = {str(info / leaf) for leaf in ("RECORD", "RECORD.jws", "RECORD.p7s")}
        paths, installed_paths, prefix_paths = ArchivePaths(), ArchivePaths(), ArchivePaths()
        expected = set()
        prefix = scripts.parent.resolve() if scripts is not None else None
        location = observed.get("location")
        site = Path(location).resolve() if isinstance(location, str) else None
        destinations: list[str | _RelocatedWheelPath | None] = []
        for member in members:
            check_deadline(name, deadline)
            path = paths.add(member.orig_filename, directory=member.is_dir())
            if member.is_dir():
                destinations.append(None)
                continue
            relative = path.as_posix()
            if path.parts[0] == data_prefix:
                if scripts is None or prefix is None or len(path.parts) < 3:
                    raise ValueError(f"{name}: dependency proof requires supported .data relocation")
                scheme = path.parts[1]
                relative = PurePosixPath(*path.parts[2:]).as_posix()
                if scheme == "data" or scheme == "scripts" and len(path.parts) == 3:
                    target = (scripts.parent if scheme == "data" else scripts) / relative
                    resolved = target.parent.resolve() / target.name
                    if not resolved.is_relative_to(prefix):
                        raise ValueError(f"{name}: installed script differs from the authenticated wheel: {target.name}")
                    prefix_relative = resolved.relative_to(prefix)
                    prefix_paths.add(prefix_relative.as_posix(), directory=False)
                    destinations.append(_RelocatedWheelPath(name, prefix, target, prefix_relative))
                    if site is not None and resolved.is_relative_to(site):
                        expected.add(resolved.relative_to(site).as_posix())
                    continue
                if scheme not in {"purelib", "platlib"}:
                    raise ValueError(f"{name}: dependency proof requires supported .data relocation")
            if site is not None and prefix is not None and site.is_relative_to(prefix):
                prefix_paths.add((site.relative_to(prefix) / relative).as_posix(), directory=False)
            else:
                installed_paths.add(relative, directory=False)
            expected.add(relative)
            destinations.append(relative)

        consumed = 0
        checks = []
        for member, destination in zip(members, destinations, strict=True):
            digest = member_digest(name, archive, member, limits, consumed, deadline)
            consumed += member.file_size
            if isinstance(destination, _RelocatedWheelPath):
                destination.verify(member.file_size, digest, deadline=deadline)
                if relocated_checks is not None:
                    checks.append(partial(destination.verify, member.file_size, digest))
            elif destination is not None and destination not in generated_records and files.get(destination) != digest:
                raise ValueError(f"{name}: installed or isolated runtime bytes differ from the published wheel: {destination}")
        check_deadline(name, deadline)
        if set(files) - expected - installer_files:
            raise ValueError(f"{name}: unpublished installed files differ from the published wheel")
        if relocated_checks is not None:
            relocated_checks.extend(checks)


def _policy_identities(root: Path) -> tuple[DependencyIdentity, ...]:
    from research_repo_tools.dependency_workflows import check_dependency_policy

    verified = check_dependency_policy(root)
    return tuple(
        dict.fromkeys(
            DependencyIdentity(
                item.source.package,
                item.version,
                item.source.url if isinstance(item.source, IndexedRelease) else INDEX if item.source.ecosystem == "python" else "https://crates.io",
            )
            for item in verified
        )
    )


def _check_build_installations(
    root: Path, name: str, version: str, locked: dict[str, Any], installed: tuple[dict[str, Any], ...], checks: list[Callable[[], None]]
) -> None:
    """Verify a separately bootstrapped controller and retain live checks on source-built installations."""
    from research_repo_tools.dependency_build_receipts import MAX_WHEEL_BYTES, verify_build_receipt
    from research_repo_tools.dependency_builds import locked_source_archive

    normal = root / os.environ.get("UV_PROJECT_ENVIRONMENT", ".venv")
    controller_scripts = Path(sysconfig.get_path("scripts"))
    builds = [(installed[0], controller_scripts)]
    if locked.get("wheels") and not (normal.exists() and normal.samefile(sys.prefix)):
        try:
            _published_wheel(name, version, locked, installed[:1], scripts=controller_scripts, relocated_checks=checks)
        except _NoMatchingWheel:
            pass  # A locked sdist may also supply the isolated runtime on this platform.
        else:
            builds.clear()
    if len(installed) == 2:
        builds.append((installed[1], normal / ("Scripts" if os.name == "nt" else "bin")))
    if not builds:
        return
    source = locked_source_archive(locked)

    def check_receipt() -> None:
        try:
            receipt = verify_build_receipt(root, name, version, source)
            for observed, directory in builds:
                verify_wheel_payload(name, receipt.payload, observed, scripts=directory, limit=MAX_WHEEL_BYTES)
        except (OSError, ValueError) as error:
            raise ValueError(f"{name}: sdist build receipt or installed wheel verification failed: {error}") from error

    check_receipt()
    checks.append(check_receipt)


def check_release_dependencies(
    root: Path, *, packages: tuple[str, ...] | None = None, progress: DependencyProgress | None = None
) -> tuple[DependencyIdentity, ...]:
    """Enforce configured upstream dependencies before release effects.

    With no explicit packages, read release.published-dependencies from the
    observed checkout. Projects with dependencies also require the canonical
    source policy. A selected dependency may never name the project itself.
    """
    with verification_budget(), reporting(progress, "release dependencies"):
        return _check_release_dependencies(root, packages=packages)


def _check_release_dependencies(root: Path, *, packages: tuple[str, ...] | None) -> tuple[DependencyIdentity, ...]:
    """Verify selected upstream dependencies against the effective lock, installed bytes, and published artifacts."""
    from research_repo_tools.dependency_build_receipts import MAX_WHEEL_BYTES
    from research_repo_tools.dependency_policy import observe_policy
    from research_repo_tools.registry import TransientRegistryError

    try:
        report("started", "local prerequisites")
        manifest = root / "pyproject.toml"
        if not manifest.is_file() and (packages is None or not packages):
            return _policy_identities(root)
        original = manifest.read_bytes()
        document = tomllib.loads(original.decode("utf-8"))
        release = _table(_table(_table(document.get("tool", {}), "tool").get(PACKAGE, {}), PACKAGE).get("release", {}), "release")
        names = set()
        for values in (release.get("published-dependencies", ()), packages if packages is not None else ()):
            names.update(dependency_names(values))
        if not names:
            return _policy_identities(root)
        if (root / "uv.toml").exists():
            raise ValueError("published dependency proof requires uv configuration in pyproject.toml, not uv.toml")
        project = _table(document.get("project", {}), "project")
        project_name = project.get("name", "")
        if not isinstance(project_name, str):
            raise ValueError("project.name must be a package name")
        original_lock = (root / "uv.lock").read_bytes()
        policy, policy_snapshot = observe_policy(root)
        build_packages = (
            policy.source_builds.packages
            if policy and policy.source_builds and any(project.ecosystem == "python" and project.directory == "." for project in policy.projects)
            else ()
        )
        installation_checks: list[Callable[[], None]] = []
        selected = []
        limits = {}
        for name in sorted(names):
            if canonicalize_name(project_name) == name:
                raise ValueError(f"{name}: published-dependencies selects the package being released; select upstream tooling only")
            requirements = _requirements(document, name)
            version = next(iter(requirements[0].specifier)).version
            if _source(document, name) is not None:
                raise ValueError(f"{name}: release requires a published registry dependency without tool.uv.sources overrides")
            locked = _locked(root, name, version)
            if locked.get("source") != {"registry": INDEX}:
                raise ValueError(f"{name}: release requires uv.lock provenance from {INDEX}")
            locked_python_artifacts(locked)
            selected.append((name, version, locked))
            limits[name] = MAX_WHEEL_BYTES if name in build_packages else MAX_INSTALLED_BYTES
        observed_by_name = _installations(root, limits)
        pending = []
        for name, version, locked in selected:
            installed = observed_by_name[name]
            for observed in installed:
                _check_installation(observed, name, version)
                if observed.get("direct_url") is not None:
                    raise ValueError(f"{name}: installed or isolated runtime has direct_url.json; release requires a registry installation")
            pending.append((name, locked["version"], locked, installed))
        # Offline freshness validates the effective entire uv project, including
        # group edges and index configuration. It cannot resolve or rewrite.
        _check_lock(root)
        for index, (name, version, locked, installed) in enumerate(pending):
            report("started", "selected runtime", checked=index, total=len(pending), detail=name)
            if name in build_packages:
                _check_build_installations(root, name, version, locked, installed, installation_checks)
            else:
                try:
                    _published_wheel(name, version, locked, installed)
                except _NoMatchingWheel as error:
                    raise ValueError(f"python:.: {error}") from error
            report("verified", "selected runtime", checked=index + 1, total=len(pending), detail=name)

        def unchanged() -> None:
            policy_snapshot.verify()
            if manifest.read_bytes() != original or (root / "uv.lock").read_bytes() != original_lock:
                raise ValueError("dependency declarations or lock changed during verification")
            current = _installations(root, limits)
            for name, _, _, installed in pending:
                if current[name] != installed:
                    raise ValueError(f"{name}: runtime changed during verification")
            for check in installation_checks:
                check()

        unchanged()
        retain_guard(unchanged, sha256(deterministic_json({"manifest": sha256(original), "lock": sha256(original_lock), "runtime": pending})))
        generic = _policy_identities(root)
        return tuple(dict.fromkeys((*[DependencyIdentity(name, version, INDEX) for name, version, _, _ in pending], *generic)))
    except TransientRegistryError as error:
        raise TransientRegistryError(
            f"release dependency provenance: {error}. Retry the read-only dependency check with the same checkout and pins. "
            "For CI evidence, retain the independently selected commit, run and attempt."
        ) from error
    except http.client.IncompleteRead as error:
        raise TransientRegistryError(
            "release dependency provenance: truncated response body. Retry the read-only dependency check with the same checkout and pins."
        ) from error
    except (ValueError, OSError, TypeError, subprocess.SubprocessError, zipfile.BadZipFile, http.client.HTTPException) as error:
        raise ValueError(f"release dependency provenance: {error}. {RECOVERY}") from error
