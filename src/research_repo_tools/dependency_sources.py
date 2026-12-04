"""Verified dependency selectors shared by Python and Cargo workflows.

Selectors carry syntax; only ``verify_source`` creates availability evidence.
The provider boundary transports bytes, never executable consumer metadata.
"""

import hashlib
import http.client
import json
import re
import tomllib
import urllib.error
from dataclasses import InitVar, asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol, TypeIs, override
from urllib.parse import quote, unquote, urlsplit

from packaging.markers import Marker
from packaging.utils import canonicalize_name, parse_sdist_filename
from packaging.version import InvalidVersion, Version

from research_repo_tools._wheel_tags import bounded_wheel_filename
from research_repo_tools.evidence import _load_json
from research_repo_tools.release_policy import _relative_path, relative_path
from research_repo_tools.toml_source import inherits_workspace
from research_repo_tools.tool_pins import SEMVER

__all__ = [
    "Artifact",
    "GitCommit",
    "IndexedRelease",
    "RegistryRelease",
    "SourceProvider",
    "VerifiedSource",
    "YankedPythonRelease",
    "parse_source",
    "verify_source",
]

type Ecosystem = Literal["python", "cargo"]
_SHA256 = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*")


class YankedPythonRelease(ValueError):
    """An otherwise valid exact PyPI release has a yanked upload."""


def package_name(ecosystem: Ecosystem, name: str) -> str:
    """Normalize a validated Python distribution name or preserve an exact Cargo crate name."""
    name = string(name, "dependency package name")
    if ecosystem == "python":
        return canonicalize_name(name, validate=True)
    if ecosystem != "cargo" or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name) is None:
        raise ValueError("expected a python package or cargo crate name")
    return name


def exact_version(ecosystem: Ecosystem, value: object, *, local: bool = False) -> str:
    """Require a canonical version, permitting a Python local label on explicitly trusted indexes."""
    if not isinstance(value, str):
        raise ValueError("dependency version must be an exact version string")
    if ecosystem == "python":
        try:
            version = Version(value)
        except InvalidVersion as error:
            raise ValueError("Python dependency requires an exact PEP 440 version") from error
        if str(version) != value or (version.local is not None and not local):
            raise ValueError("Python dependency requires a canonical PEP 440 version supported by its registry")
    elif ecosystem != "cargo" or SEMVER.fullmatch(value) is None:
        raise ValueError("Cargo dependency requires an exact SemVer version")
    return value


def index_url(value: object) -> str:
    """Validate and normalize a Simple index URL without changing its path."""
    from research_repo_tools.registry import pypi_destination

    parsed = urlsplit(pypi_destination(string(value, "index URL").removesuffix("/")))
    authority = parsed.netloc.lower()
    if parsed.port == 443:
        authority = authority.rsplit(":", 1)[0]
    return parsed._replace(netloc=authority).geturl()


def locked_index_url(value: object) -> str:
    """Require the lock to name only the selected registry."""
    origin = table(value, "locked index source")
    if set(origin) != {"registry"}:
        raise ValueError("locked Python source differs from the authorized release index pin")
    return index_url(origin["registry"])


def relative_directory(value: object, *, patterns: bool = False) -> str:
    """Require a normalized portable directory without traversal components."""
    if not isinstance(value, str):
        raise ValueError("dependency directory must be a portable relative POSIX path")
    return "." if value == "." else _relative_path(value, patterns=patterns)


@dataclass(frozen=True, slots=True)
class RegistryRelease:
    """An exact Python or Cargo package version selected from its registry."""

    ecosystem: Ecosystem
    package: str
    version: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "package", package_name(self.ecosystem, self.package))
        exact_version(self.ecosystem, self.version)


@dataclass(frozen=True, slots=True)
class IndexedRelease(RegistryRelease):
    """An exact Python wheel release authorized for one explicit uv source."""

    index: str
    url: str
    artifact_hosts: tuple[str, ...]
    marker: str | None = None

    @override
    def __post_init__(self) -> None:
        from research_repo_tools.registry import pypi_destination

        if self.ecosystem != "python" or re.fullmatch(r"[A-Za-z0-9._-]+", string(self.index, "index name")) is None:
            raise ValueError("alternate index sources require a named Python index")
        object.__setattr__(self, "package", package_name("python", self.package))
        exact_version("python", self.version, local=True)
        object.__setattr__(self, "url", index_url(self.url))
        if isinstance(self.artifact_hosts, (str, bytes)) or not self.artifact_hosts:
            raise ValueError("index source requires an explicit list of authorized artifact hosts")
        hosts = tuple(self.artifact_hosts)
        for host in hosts:
            if re.fullmatch(r"[a-z0-9.-]+(?::[0-9]+)?", string(host, "artifact host")) is None:
                raise ValueError("artifact hosts must be explicit lowercase HTTPS authorities")
            pypi_destination(f"https://{host}")
        if len(set(hosts)) != len(hosts):
            raise ValueError("artifact hosts must be distinct")
        object.__setattr__(self, "artifact_hosts", tuple(sorted(hosts)))
        if self.marker is not None:
            object.__setattr__(self, "marker", str(Marker(string(self.marker, "source marker"))))


def locked_packages(path: Path) -> list[dict[str, Any]]:
    """Read the named package entries common to native uv and Cargo locks."""
    document = tomllib.loads(path.read_text(encoding="utf-8"))
    packages = document.get("package")
    if not isinstance(packages, list) or any(not isinstance(item, dict) or not isinstance(item.get("name"), str) for item in packages):
        raise ValueError(f"{path.name} must contain named package tables")
    return packages


def locked_artifact_requirements(index: IndexedRelease | None) -> str:
    """Describe the selected registry's lockfile requirements on a validation error."""
    if index is None:
        return "locked artifact requires a unique PyPI URL, SHA-256 and positive byte size if present"
    return f"locked artifact from index {index.index} requires a unique HTTPS URL on {', '.join(index.artifact_hosts)}, SHA-256 and a positive byte size if present"


def locked_python_artifacts(locked: dict[str, Any], *, index: IndexedRelease | None = None) -> tuple[dict[str, Any], ...]:
    """Read the available lock records without requiring a sibling distribution."""
    wheels = locked.get("wheels", [])
    if not isinstance(wheels, list) or ("sdist" in locked and not isinstance(locked["sdist"], dict)):
        raise ValueError(f"{locked.get('name')}: expected a wheels array and an sdist table when present")
    artifacts = (*((locked["sdist"],) if "sdist" in locked else ()), *wheels)
    if not artifacts:
        raise ValueError(f"{locked.get('name')}: no locked wheel or sdist artifacts")
    if index is not None and "sdist" in locked:
        raise ValueError("alternate index release proof requires locked wheels only")
    seen = set()
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            raise ValueError("locked artifact must be a table")
        url, digest, size = artifact.get("url"), artifact.get("hash"), artifact.get("size")
        if not isinstance(url, str):
            raise ValueError(f"{locked.get('name')}: {locked_artifact_requirements(index)}")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc not in (("files.pythonhosted.org",) if index is None else index.artifact_hosts):
            raise ValueError(f"{locked.get('name')}: locked artifact requires a supported registry URL. {locked_artifact_requirements(index)}")
        if (
            "?" in url
            or "#" in url
            or "\\" in url
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)
            or url in seen
            or not isinstance(digest, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
            or ("size" in artifact and (type(size) is not int or size <= 0))
        ):
            raise ValueError(f"{locked.get('name')}: {locked_artifact_requirements(index)}")
        filename = unquote(parsed.path.rsplit("/", 1)[-1])
        if artifact.get("filename", filename) != filename:
            raise ValueError(f"{locked.get('name')}: locked artifact filename differs from its URL")
        if index is None and not filename.endswith((".tar.gz", ".zip") if artifact is locked.get("sdist") else ".whl"):
            raise ValueError(f"{locked.get('name')}: locked artifact filename has the wrong wheel or sdist extension")
        seen.add(url)
    return artifacts


@dataclass(frozen=True, slots=True)
class GitCommit:
    """A dependency selected by GitHub repository, full commit ID, and package directory."""

    ecosystem: Ecosystem
    package: str
    repository: str
    commit: str
    directory: str = "."

    def __post_init__(self) -> None:
        object.__setattr__(self, "package", package_name(self.ecosystem, self.package))
        if _REPOSITORY.fullmatch(string(self.repository, "repository")) is None or self.repository.endswith(".git"):
            raise ValueError("repository must be a GitHub owner/name without URL or .git suffix")
        if _COMMIT.fullmatch(string(self.commit, "commit SHA")) is None:
            raise ValueError("development source requires a full lowercase 40-character commit SHA")
        relative_directory(self.directory)

    @property
    def url(self) -> str:
        """Return the GitHub HTTPS clone URL for the selected repository."""
        return f"https://github.com/{self.repository}.git"


type Source = RegistryRelease | GitCommit


def _is_table(value: object) -> TypeIs[dict[str, object]]:
    return isinstance(value, dict) and all(isinstance(key, str) for key in value)


def table(value: object, context: str) -> dict[str, object]:
    """Require a mapping with string keys and identify the field in diagnostics."""
    if not _is_table(value):
        raise ValueError(f"{context} must be a table")
    return value


def string(value: object, context: str) -> str:
    """Require a nonempty string and identify the field in diagnostics."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{context} must be a nonempty string")
    return value


def parse_source(value: object) -> Source:
    """Parse one exact source; unknown or competing selectors are errors."""
    data = table(value, "dependency source")
    ecosystem = data.get("ecosystem")
    if ecosystem not in ("python", "cargo"):
        raise ValueError("dependency ecosystem must be python or cargo")
    kind: Ecosystem = "python" if ecosystem == "python" else "cargo"
    name = string(data.get("package"), "dependency package")
    if set(data) == {"ecosystem", "package", "version"}:
        return RegistryRelease(kind, name, string(data["version"], "version"))
    if set(data) in ({"ecosystem", "package", "github", "commit"}, {"ecosystem", "package", "github", "commit", "directory"}):
        return GitCommit(kind, name, string(data["github"], "github"), string(data["commit"], "commit"), relative_directory(data.get("directory", ".")))
    raise ValueError("select only an exact version or github plus commit (and optional directory)")


class SourceProvider(Protocol):
    """Read bounded exact-URL bytes; raise on absence, redirect or lookup failure."""

    def read(self, url: str) -> bytes:
        """Return the bytes for the requested source URL."""
        ...


class HttpSourceProvider:
    """The network reader used to obtain registry and GitHub dependency evidence."""

    def read(self, url: str) -> bytes:
        """Read source bytes with the transport and response limits for the destination host."""
        from research_repo_tools import registry
        from research_repo_tools._registry_requests import _identity, read_registry
        from research_repo_tools.tooling_runtime import _read

        parsed = urlsplit(url)
        host = parsed.netloc
        if host in {"pypi.org", "crates.io", "files.pythonhosted.org", "static.crates.io"}:
            try:
                return read_registry(url, limit=registry.MAX_BYTES if host in {"files.pythonhosted.org", "static.crates.io"} else 1024 * 1024)
            except urllib.error.HTTPError as error:
                raise ValueError(f"registry GET failed with HTTP {error.code} for {_identity(parsed)}; availability is unproven") from None
            except http.client.HTTPException as error:
                raise ValueError(f"registry GET failed for {_identity(parsed)}; availability is unproven") from error
        return _read(url)


@dataclass(frozen=True, slots=True)
class Artifact:
    """The published filename, URL, SHA-256, and byte count for one source artifact."""

    filename: str
    url: str
    sha256: str
    size: int | None
    index_source: InitVar[IndexedRelease | None] = None

    def matches_lock(self, url: str, digest: str, size: int | None) -> bool:
        """Match the URL, digest and any byte counts supplied by both sources."""
        return self.url == url and self.sha256 == digest and (size is None or self.size in (size, None))

    def __post_init__(self, index_source: IndexedRelease | None) -> None:
        if "/" in relative_path(self.filename):
            raise ValueError("artifact requires a plain filename")
        if _SHA256.fullmatch(string(self.sha256, "artifact SHA-256")) is None or (
            (self.size is not None or index_source is None) and (type(self.size) is not int or self.size <= 0)
        ):
            raise ValueError("artifact requires a SHA-256 and positive byte size")
        url = string(self.url, "artifact URL")
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.netloc not in (index_source.artifact_hosts if index_source is not None else ("files.pythonhosted.org", "static.crates.io"))
            or "\\" in url
            or "?" in url
            or "#" in url
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)
        ):
            raise ValueError("artifact requires an uncredentialed supported registry URL")


@dataclass(frozen=True, slots=True, init=False)
class VerifiedSource:
    """In-process availability evidence, never accepted by deserialization.

    Read-only checks in one verification pass share this registry observation.
    A subsequent pass refreshes availability. Publication callers obtain a
    fresh observation before mutation. Metadata fingerprints identify the
    observation and confer no trust on saved JSON.
    """

    source: Source
    version: str
    artifacts: tuple[Artifact, ...]
    metadata_sha256: str

    def __init__(self) -> None:
        raise TypeError("use verify_source to obtain a VerifiedSource")


def _verified(source: Source, version: str, artifacts: tuple[Artifact, ...]) -> VerifiedSource:
    artifacts = tuple(sorted(artifacts, key=lambda item: item.filename))
    identity = json.dumps(
        {"source": asdict(source), "version": version, "artifacts": [asdict(item) for item in artifacts]},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    result = object.__new__(VerifiedSource)
    object.__setattr__(result, "source", source)
    object.__setattr__(result, "version", version)
    object.__setattr__(result, "artifacts", artifacts)
    object.__setattr__(result, "metadata_sha256", hashlib.sha256(identity).hexdigest())
    return result


def _source_bytes(provider: SourceProvider, url: str) -> bytes:
    """Read one bounded metadata response from the selected source provider."""
    payload: object = provider.read(url)
    if not isinstance(payload, bytes) or len(payload) > 1024 * 1024:
        raise ValueError("source metadata must be bounded bytes")
    return payload


def matches_pypi_version(observed: object, requested: str) -> bool:
    """Compare a Python distribution's observed version with an exact selection under PEP 440."""
    if not isinstance(observed, str):
        return False
    try:
        return Version(observed) == Version(requested)
    except InvalidVersion:
        return False


def _pypi_uploads(source: RegistryRelease, provider: SourceProvider) -> tuple[dict[str, object], ...]:
    data = table(
        _load_json(_source_bytes(provider, f"https://pypi.org/pypi/{source.package}/{source.version}/json"), "dependency source metadata"), "source metadata"
    )
    info = table(data.get("info"), "PyPI package")
    if canonicalize_name(string(info.get("name"), "PyPI name")) != source.package or not matches_pypi_version(info.get("version"), source.version):
        raise ValueError("published Python package identity differs")
    uploads = data.get("urls")
    if not isinstance(uploads, list) or not uploads:
        raise ValueError("published Python release has no artifacts")
    return tuple(table(raw, "PyPI artifact") for raw in uploads)


def _pypi_artifact(source: RegistryRelease, upload: dict[str, object]) -> Artifact:
    filename = string(upload.get("filename"), "artifact filename")
    kind = upload.get("packagetype")
    if type(upload.get("yanked")) is not bool or kind not in ("bdist_wheel", "sdist"):
        raise ValueError("published Python artifact has invalid availability or an unsupported type")
    parsed = bounded_wheel_filename(filename) if kind == "bdist_wheel" else parse_sdist_filename(filename)
    if parsed[0] != source.package or parsed[1] != Version(source.version):
        raise ValueError("artifact filename identifies a different package/version")
    size = upload.get("size")
    if type(size) is not int:
        raise ValueError("artifact size must be an integer")
    artifact = Artifact(filename, string(upload.get("url"), "artifact URL"), string(table(upload.get("digests"), "digests").get("sha256"), "digest"), size)
    parsed_url = urlsplit(artifact.url)
    if parsed_url.netloc != "files.pythonhosted.org" or unquote(parsed_url.path.rsplit("/", 1)[-1]) != filename:
        raise ValueError("Python artifact must come from PyPI with the published filename")
    return artifact


def _observe_pypi_release(source: RegistryRelease, provider: SourceProvider) -> tuple[VerifiedSource, tuple[dict[str, object], ...]]:
    """Verify artifact identities and return the uploads from that same exact-version response."""
    records = _pypi_uploads(source, provider)
    artifacts = tuple(_pypi_artifact(source, upload) for upload in records)
    if len({item.url for item in artifacts}) != len(artifacts) or len({item.filename for item in artifacts}) != len(artifacts):
        raise ValueError("published artifacts contain duplicate identities")
    if any(upload["yanked"] for upload in records):
        raise YankedPythonRelease("published Python artifact is yanked")
    return _verified(source, source.version, artifacts), records


def published_archive(source: RegistryRelease, filename: str) -> Artifact:
    """Observe the exact non-yanked registry file selected for a local archive check."""
    provider = HttpSourceProvider()
    if source.ecosystem == "cargo":
        (artifact,) = verify_source(source, provider=provider).artifacts
        if artifact.filename != filename:
            raise ValueError(f"expected crates.io filename {artifact.filename}")
        return artifact
    records = _pypi_uploads(source, provider)
    matches = [upload for upload in records if upload.get("filename") == filename]
    if len(matches) != 1:
        raise ValueError("selected filename is missing or ambiguous on PyPI")
    upload = matches[0]
    artifact = _pypi_artifact(source, upload)
    if upload["yanked"] or sum(record.get("url") == artifact.url for record in records) != 1:
        raise ValueError("selected PyPI upload is yanked or its URL is ambiguous")
    return artifact


def verify_source(source: Source, *, provider: SourceProvider | None = None, release: bool = False) -> VerifiedSource:
    """Verify an exact public registry release or GitHub commit without processes.

    Python supports static project metadata and public PEP 440 versions. Cargo
    supports SemVer and explicit workspace version inheritance. Registry proof
    binds eligible artifact URLs, sizes and hashes; consumers check native locks.
    """
    if not isinstance(source, (RegistryRelease, GitCommit)):
        raise TypeError("source must be a parsed RegistryRelease or GitCommit")
    if release and isinstance(source, GitCommit):
        raise ValueError("release requires a published registry source; commits are development-only")
    if isinstance(source, IndexedRelease):
        from research_repo_tools.dependency_indexes import index_wheels

        return _verified(source, source.version, index_wheels(source, provider))
    if provider is None:
        provider = HttpSourceProvider()

    def json(url: str) -> dict[str, object]:
        return table(_load_json(_source_bytes(provider, url), "dependency source metadata"), "source metadata")

    if isinstance(source, GitCommit):
        repository = json(f"https://api.github.com/repos/{source.repository}")
        if repository.get("full_name") != source.repository:
            raise ValueError("repository identity differs from the requested GitHub repository")
        commit = json(f"https://api.github.com/repos/{source.repository}/git/commits/{source.commit}")
        if commit.get("sha") != source.commit:
            raise ValueError("GitHub returned a different commit")
        filename = "pyproject.toml" if source.ecosystem == "python" else "Cargo.toml"
        prefix = f"https://raw.githubusercontent.com/{source.repository}/{source.commit}/"
        path = (PurePosixPath(source.directory) / filename).as_posix()
        manifest_bytes = _source_bytes(provider, prefix + quote(path))
        manifest = tomllib.loads(manifest_bytes.decode("utf-8"))
        project = table(manifest.get("project" if source.ecosystem == "python" else "package"), "upstream package")
        verified_manifests: dict[str, dict[str, object]] = {}
        if package_name(source.ecosystem, string(project.get("name"), "upstream package name")) != source.package:
            raise ValueError("commit manifest identifies a different package")
        if source.ecosystem == "cargo":
            tree_sha = string(table(commit.get("tree"), "commit tree").get("sha"), "tree SHA")
            if _COMMIT.fullmatch(tree_sha) is None:
                raise ValueError("commit tree must have an immutable SHA")
            tree = json(f"https://api.github.com/repos/{source.repository}/git/trees/{tree_sha}?recursive=1")
            entries = tree.get("tree")
            if tree.get("sha") != tree_sha or tree.get("truncated") is not False or not isinstance(entries, list):
                raise ValueError("Cargo commit requires a complete, matching repository tree")
            manifests = []
            seen = set()
            matches = []
            for raw in entries:
                entry = table(raw, "Git tree entry")
                member = string(entry.get("path"), "Git tree path")
                if "\0" in member or any(part in {"", ".", ".."} for part in member.split("/")):
                    raise ValueError("Git tree paths must be normalized relative paths without traversal")
                if member in seen:
                    raise ValueError("Git tree contains duplicate paths")
                seen.add(member)
                if PurePosixPath(member).name == "Cargo.toml":
                    if entry.get("type") != "blob" or entry.get("mode") not in {"100644", "100755"}:
                        raise ValueError("Cargo manifest must be a regular Git blob")
                    manifests.append((member, entry.get("sha")))
            if not manifests or len(manifests) > 100:
                raise ValueError("Cargo source proof supports 1..100 repository manifests")
            for member, blob in manifests:
                payload = manifest_bytes if member == path else _source_bytes(provider, prefix + quote(member))
                if hashlib.sha1(f"blob {len(payload)}\0".encode() + payload).hexdigest() != blob:
                    raise ValueError("Cargo manifest bytes differ from the verified commit tree")
                verified_manifests[member] = tomllib.loads(payload.decode("utf-8"))
                package = table(verified_manifests[member].get("package", {}), "Cargo package")
                if package.get("name") == source.package:
                    matches.append(member)
            if matches != [path]:
                raise ValueError("Cargo repository must contain exactly one requested package at the selected directory")
        version = project.get("version")
        if source.ecosystem == "cargo" and inherits_workspace(version):
            # Find the nearest ancestor workspace; never infer inheritance from
            # a repository root unrelated to this package.
            directory = PurePosixPath(source.directory)
            for parent in (directory, *directory.parents):
                ancestor = verified_manifests.get((parent / "Cargo.toml").as_posix())
                if ancestor is not None and "workspace" in ancestor:
                    version = table(table(ancestor["workspace"], "workspace").get("package"), "workspace.package").get("version")
                    break
        dynamic = project.get("dynamic", [])
        if not isinstance(dynamic, list):
            raise ValueError("dynamic metadata must be an array")
        if source.ecosystem == "python" and "version" in dynamic:
            raise ValueError("dynamic upstream version metadata cannot provide inert source proof")
        return _verified(source, exact_version(source.ecosystem, version), ())
    if source.ecosystem == "python":
        verified, _ = _observe_pypi_release(source, provider)
        return verified
    data = json(f"https://crates.io/api/v1/crates/{source.package}/{source.version}")
    info = table(data.get("version"), "crates.io version")
    if info.get("crate") != source.package or info.get("num") != source.version or info.get("yanked") is not False:
        raise ValueError("published Cargo package identity differs or is yanked")
    size = info.get("crate_size")
    if type(size) is not int:
        raise ValueError("published Cargo archive requires its byte size")
    filename = f"{source.package}-{source.version}.crate"
    artifact = Artifact(filename, f"https://static.crates.io/crates/{source.package}/{filename}", string(info.get("checksum"), "crate checksum"), size)
    return _verified(source, source.version, (artifact,))
