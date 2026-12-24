"""Exact-commit release evidence and immutable approval handoffs.

Signed source validation, retained Cargo archives and Python distributions are
different guarantees.
This module never obtains publishing credentials, executes consumer code, builds
packages, signs documents, or uploads to a registry. Consumers own those gates.
"""

import gzip
import hashlib
import io
import re
import tarfile
import tempfile
import tomllib
import zlib
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Literal, assert_never

from research_repo_tools._archive_paths import ArchivePaths
from research_repo_tools._parsed_values import positive_integer
from research_repo_tools.evidence import deterministic_json
from research_repo_tools.registry import pypi_destination
from research_repo_tools.release_validation import (
    MAX_BYTES,
    ArtifactBackup,
    ValidationPolicy,
    _canonical_main_run,
    _commit,
    artifact_identity,
    distribution_names,
    download_artifact,
    parse_release_json,
    read_pages,
    select_main_run,
    validate_jobs,
    validate_run,
    verify_attestation,
    verify_distributions,
)

__all__ = [
    "CargoArchivePolicy",
    "EvidencePolicy",
    "PythonDistributionPolicy",
    "PythonEvidencePolicy",
    "SignedSourcePolicy",
    "create_evidence_manifest",
    "verify_cargo_archive",
    "verify_release_evidence",
]

MANIFEST = "validation.json"
BUNDLE = "validation.sigstore.json"
SCHEMA = "research-repo-tools/release-evidence/v1"
SELECTION_SCHEMA = "research-repo-tools/release-selection/v1"
MAX_CRATE_BYTES = 64 * 1024 * 1024
MAX_CRATE_MEMBERS = 4096
MAX_METADATA_BYTES = 1024 * 1024


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("expected a release evidence object")
    return value


def _positive(value: Any) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("expected a positive evidence identity")
    return value


def _version(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", value) is None:
        raise ValueError("release evidence requires a stable X.Y.Z version")
    return value


def _package(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", value) is None:
        raise ValueError("expected a portable Cargo package name")
    return value


def _relative(value: str) -> str:
    if (
        not isinstance(value, str)
        or "\\" in value
        or ":" in value
        or (value and (PurePosixPath(value).is_absolute() or str(PurePosixPath(value)) != value or ".." in PurePosixPath(value).parts))
    ):
        raise ValueError("path_in_vcs must be an empty or canonical relative POSIX path")
    return value


@dataclass(frozen=True, slots=True)
class PythonDistributionPolicy:
    """Exact filename templates and destination state, frozen into Python evidence.

    ``index_url=None`` is explicitly undecided and requires separate publication
    approval; omission retains the existing PyPI-bound default.
    Only {version} substitution is supported. Freshness bounds the original
    push run and artifact creation; a rerun cannot refresh an old source run.
    max_distribution_bytes bounds payloads separately from the artifact envelope.
    """

    files: tuple[str, ...]
    index_url: str | None = "https://pypi.org"
    max_age_seconds: int = 30 * 24 * 60 * 60
    max_distribution_bytes: int = 256 * 1024 * 1024

    def __post_init__(self) -> None:
        object.__setattr__(self, "files", tuple(self.files))
        if not self.files or any(not isinstance(name, str) or "{version}" not in name for name in self.files):  # ty: ignore[redundant-condition-strict]  Validate untyped policy input.
            raise ValueError("Python distribution files require explicit {version} filename templates")
        if self.index_url is not None:
            pypi_destination(self.index_url)
        positive_integer(self.max_age_seconds, "Python evidence max_age_seconds")
        if type(self.max_distribution_bytes) is not int or not 0 < self.max_distribution_bytes <= 2 * 1024 * 1024 * 1024:
            raise ValueError("Python evidence max_distribution_bytes must be an integer from 1 byte through 2 GiB")

    @property
    def max_artifact_bytes(self) -> int:
        """Allow evidence and ZIP framing beyond the distribution payload budget."""
        return self.max_distribution_bytes + 64 * 1024 * 1024

    def filenames(self, package: str, version: str) -> tuple[str, ...]:
        """Expand the declared distribution filenames for the package and version and validate the result."""
        return distribution_names(f"v{version}", package=package, filenames=tuple(name.replace("{version}", version) for name in self.files))


type _SigningJob = tuple[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class _EvidencePolicy:
    validation: ValidationPolicy
    package: str
    artifact_prefix: str
    path_in_vcs: str = field(default="", kw_only=True)

    def _validate(self, package_kind: str, signing_job: _SigningJob | None) -> None:
        if not isinstance(self.validation, ValidationPolicy):
            raise TypeError("validation must be a ValidationPolicy")
        if package_kind == "python":
            distribution_names("v0.0.0", package=self.package)
        else:
            _package(self.package)
        _relative(self.path_in_vcs)
        if not isinstance(self.artifact_prefix, str) or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", self.artifact_prefix) is None:
            raise ValueError("artifact prefix must contain portable letters, digits, hyphens or underscores")
        if signing_job is not None:
            checked = replace(self.validation, required_steps=(signing_job,), runner_labels=()).required_steps[0]
            if checked[0] in dict(self.validation.required_steps):
                raise ValueError("signing job must be separate from the jobs it attests")
            object.__setattr__(self, "signing_job", checked)


@dataclass(frozen=True, slots=True)
class SignedSourcePolicy(_EvidencePolicy):
    """Require a separate signing job for source evidence."""

    signing_job: _SigningJob
    package_kind: Literal["auto", "cargo", "python"] = "auto"
    guarantee: ClassVar[Literal["signed-source"]] = "signed-source"
    distributions: ClassVar[None] = None

    def __post_init__(self) -> None:
        if self.signing_job is None:
            raise ValueError("signed source validation requires a signing job")
        if self.package_kind not in ("auto", "cargo", "python"):
            raise ValueError("package kind must be auto, cargo or python")
        self._validate(self.package_kind, self.signing_job)


@dataclass(frozen=True, slots=True)
class CargoArchivePolicy(_EvidencePolicy):
    """Require a retained Cargo archive and its tool identities."""

    signing_job: _SigningJob | None = None
    package_kind: Literal["auto", "cargo"] = "auto"
    guarantee: ClassVar[Literal["cargo-archive"]] = "cargo-archive"
    distributions: ClassVar[None] = None

    def __post_init__(self) -> None:
        if self.package_kind not in ("auto", "cargo"):
            raise ValueError("Cargo archive evidence requires auto or cargo package kind")
        self._validate(self.package_kind, self.signing_job)


@dataclass(frozen=True, slots=True)
class PythonEvidencePolicy(_EvidencePolicy):
    """Require the declared Python distributions and destination policy."""

    distributions: PythonDistributionPolicy
    signing_job: _SigningJob | None = None
    package_kind: ClassVar[Literal["python"]] = "python"
    guarantee: ClassVar[Literal["python-distributions"]] = "python-distributions"

    def __post_init__(self) -> None:
        self._validate(self.package_kind, self.signing_job)
        if not isinstance(self.distributions, PythonDistributionPolicy):
            raise ValueError("Python distribution evidence requires a distribution policy")
        self.distributions.filenames(self.package, "0.0.0")


type EvidencePolicy = SignedSourcePolicy | CargoArchivePolicy | PythonEvidencePolicy


def _policy(policy: EvidencePolicy) -> dict[str, Any]:
    validation = policy.validation
    result = {
        "repository": validation.repository,
        "workflow": validation.workflow,
        "workflow_name": validation.workflow_name,
        "ref": f"refs/heads/{validation.branch}",
        "event": "push",
        "required_steps": {name: list(steps) for name, steps in validation.required_steps},
        "runner_labels": {name: list(labels) for name, labels in validation.runner_labels},
        "artifact_prefix": policy.artifact_prefix,
        "guarantee": policy.guarantee,
        "signing_job": None if policy.signing_job is None else {policy.signing_job[0]: list(policy.signing_job[1])},
        "path_in_vcs": policy.path_in_vcs,
    }
    # Preserve existing Cargo/source records when callers keep automatic identity.
    if policy.package_kind != "auto":
        result["package_kind"] = policy.package_kind
    if policy.distributions is not None:
        result["distributions"] = {
            "files": list(policy.distributions.files),
            "index_url": policy.distributions.index_url,
            "max_age_seconds": policy.distributions.max_age_seconds,
            "max_distribution_bytes": policy.distributions.max_distribution_bytes,
        }
    return result


def _run_identity(run: dict[str, Any]) -> dict[str, Any]:
    return {
        **{key: run[key] for key in ("id", "run_attempt", "head_sha", "head_branch", "workflow_id", "path", "name", "event")},
        "repository_id": run["repository"]["id"],
        "head_repository_id": run["head_repository"]["id"],
    }


def _current(policy: EvidencePolicy, commit: str, identifier: int, attempt: int, read: Callable[[str], Any], *, completed: bool = True) -> dict[str, Any]:
    identifier, attempt = _positive(identifier), _positive(attempt)
    run = _object(read(f"actions/runs/{identifier}"))
    workflow = _object(read(f"actions/workflows/{PurePosixPath(policy.validation.workflow).name}"))
    validate_run(policy.validation, run, commit, workflow, completed=completed)
    if (run["id"], run["run_attempt"]) != (identifier, attempt):
        raise ValueError("selected run or attempt changed; inspect the original evidence before retrying")
    return _canonical_main_run(policy.validation, run)


def _jobs(policy: EvidencePolicy, run: dict[str, Any], read: Callable[[str], Any], *, signing: bool) -> dict[str, int]:
    jobs = read_pages(read, f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs", "jobs")
    validation = policy.validation
    if signing and policy.signing_job is not None:
        validation = replace(validation, required_steps=(*validation.required_steps, policy.signing_job))
    return validate_jobs(validation, run, jobs)


def _tools(value: Mapping[str, str]) -> dict[str, str]:
    if set(value) != {"cargo", "rustc"} or any(not isinstance(item, str) or not item.strip() for item in value.values()):  # ty: ignore[redundant-condition-strict]  Validate untyped manifest tools.
        raise ValueError("Cargo evidence requires nonempty cargo and rustc tool identities")
    return dict(value)


def _bounded_file(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError("evidence must be a regular file, not a link")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ValueError("evidence file exceeds the nonempty byte bound")
    return data


def _cargo_identity(payload: bytes, package: str, version: str) -> tuple[str, str]:
    """Read a bounded package's clean Git identity without extracting any files."""
    try:
        return _read_cargo_identity(payload, package, version)
    except (OSError, EOFError, zlib.error, tarfile.TarError) as error:
        raise ValueError("Cargo archive is not a readable gzip/tar package") from error


def _read_cargo_identity(payload: bytes, package: str, version: str) -> tuple[str, str]:
    prefix = f"{package}-{version}"
    with gzip.GzipFile(fileobj=io.BytesIO(payload)) as compressed:
        expanded = compressed.read(MAX_CRATE_BYTES + 1)
    if len(expanded) > MAX_CRATE_BYTES:
        raise ValueError("Cargo archive expanded size exceeds the release bound")
    with tarfile.open(fileobj=io.BytesIO(expanded), mode="r:") as archive:
        paths = ArchivePaths()
        metadata: dict[str, bytes] = {}
        for count, member in enumerate(archive, 1):
            name = PurePosixPath(member.name)
            if count > MAX_CRATE_MEMBERS:
                raise ValueError("Cargo archive inventory exceeds the release bound")
            if (
                not member.isfile()
                or member.sparse is not None
                or not member.name.startswith(f"{prefix}/")
                or str(name) != member.name
                or not 0 <= member.size <= len(expanded) - member.offset_data
            ):
                raise ValueError("Cargo archive must contain unique regular package files with safe paths")
            paths.add(member.name, directory=False)
            if member.name in (f"{prefix}/.cargo_vcs_info.json", f"{prefix}/Cargo.toml"):
                if member.size > MAX_METADATA_BYTES:
                    raise ValueError("Cargo archive metadata exceeds the release bound")
                content = archive.extractfile(member)
                if content is not None:
                    with content:
                        metadata[name.name] = content.read()
        if set(metadata) != {".cargo_vcs_info.json", "Cargo.toml"}:
            raise ValueError("Cargo archive lacks source or package metadata")
    identity = _object(parse_release_json(metadata[".cargo_vcs_info.json"]))
    packaged = _object(tomllib.loads(metadata["Cargo.toml"].decode("utf-8")).get("package"))
    git = _object(identity.get("git"))
    if "path_in_vcs" not in identity or git.get("dirty", False) is not False or (packaged.get("name"), packaged.get("version")) != (package, version):
        raise ValueError("Cargo archive source/package/version differs from the clean release identity")
    return _commit(git.get("sha1", "")), _relative(identity["path_in_vcs"])


def verify_cargo_archive(archive: Path, package: str, version: str, commit: str, *, path_in_vcs: str = "") -> str:
    """Inspect bounded gzip/tar and source/package metadata without extraction.

    Return the original archive's SHA-256. This is an integrity/identity check;
    it does not prove native tests, feature checks, signatures or registry upload.
    """
    payload = _bounded_file(archive, MAX_CRATE_BYTES)
    if _cargo_identity(payload, _package(package), _version(version)) != (_commit(commit), _relative(path_in_vcs)):
        raise ValueError("Cargo archive source/package/version differs from the clean release identity")
    return hashlib.sha256(payload).hexdigest()


def _manifest(policy: EvidencePolicy, version: str, run: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "policy": _policy(policy),
        "package": {"name": policy.package, "version": _version(version)},
        "run": _run_identity(_canonical_main_run(policy.validation, run)),
    }


@dataclass(frozen=True, slots=True)
class _CargoArchiveInputs:
    archive: Path
    tools: dict[str, str]


@dataclass(frozen=True, slots=True)
class _PythonDistributionInputs:
    directory: Path
    policy: PythonDistributionPolicy


type _ManifestInputs = Literal["signed-source"] | _CargoArchiveInputs | _PythonDistributionInputs


def _manifest_inputs(policy: EvidencePolicy, archive: Path | None, tools: Mapping[str, str] | None, distributions: Path | None) -> _ManifestInputs:
    if distributions is not None and policy.guarantee != "python-distributions":
        raise ValueError("distribution inputs require Python distribution evidence")
    match policy.guarantee:
        case "signed-source":
            if archive is not None or tools is not None:
                raise ValueError("signed source evidence does not establish Cargo archive identity")
            return "signed-source"
        case "python-distributions":
            if distributions is None or archive is not None or tools is not None or policy.distributions is None:
                raise ValueError("Python evidence requires retained distributions without Cargo archive/tools")
            return _PythonDistributionInputs(distributions, policy.distributions)
        case "cargo-archive":
            if archive is None or tools is None:
                raise ValueError("Cargo evidence requires the retained archive and producer tools")
            return _CargoArchiveInputs(archive, _tools(tools))
        case _:
            assert_never(policy.guarantee)


def create_evidence_manifest(
    policy: EvidencePolicy,
    version: str,
    commit: str,
    run_id: int,
    attempt: int,
    read: Callable[[str], Any],
    *,
    archive: Path | None = None,
    tools: Mapping[str, str] | None = None,
    distributions: Path | None = None,
) -> bytes:
    """Create bytes to retain/sign in the executing trusted push attempt.

    The consumer independently observes checkout/package identity and passes its
    executing run/attempt. Signed-source creation requires completed validation
    jobs. Cargo creation checks an archive already verified by consumer-owned
    Cargo gates; completed gates are required when consuming the finished run.
    """
    _version(version)
    inputs = _manifest_inputs(policy, archive, tools, distributions)
    run = _current(policy, commit, run_id, attempt, read, completed=False)
    document = _manifest(policy, version, run)
    match inputs:
        case "signed-source":
            document["jobs"] = _jobs(policy, run, read, signing=False)
        case _PythonDistributionInputs(directory, distribution_policy):
            document["files"] = verify_distributions(
                directory,
                f"v{version}",
                package=policy.package,
                filenames=distribution_policy.filenames(policy.package, version),
                max_total_bytes=distribution_policy.max_distribution_bytes,
            )
            document["jobs"] = _jobs(policy, run, read, signing=False)
        case _CargoArchiveInputs(crate, producer_tools):
            document["archive"] = {
                "file": f"{policy.package}-{version}.crate",
                "sha256": verify_cargo_archive(crate, policy.package, version, commit, path_in_vcs=policy.path_in_vcs),
                "tools": producer_tools,
            }
        case _:
            assert_never(inputs)
    if _run_identity(_current(policy, commit, run_id, attempt, read, completed=False)) != document["run"]:
        raise ValueError("run identity changed while creating evidence")
    payload = deterministic_json(document)
    if policy.distributions is not None and len(payload) > MAX_METADATA_BYTES:
        raise ValueError("Python evidence manifest exceeds the metadata byte bound")
    return payload


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


def _last_upload_us(created: datetime, expires: datetime, max_age_seconds: int) -> int:
    """Return the last eligible UTC microsecond, including maximum age and excluding artifact expiry."""
    return min((created - _EPOCH) // _MICROSECOND + max_age_seconds * 1_000_000, (expires - _EPOCH) // _MICROSECOND - 1)


def _verified_upload_deadline(selection: dict[str, Any]) -> int:
    """Recover the deadline from a Python selection already authenticated by verify_release_evidence."""
    if selection.get("schema") != SELECTION_SCHEMA or _object(selection.get("policy")).get("guarantee") != "python-distributions":
        raise ValueError("an upload deadline requires verified Python distribution evidence with a freshness policy")
    dates = _object(selection["freshness"])
    age = _positive(_object(selection["policy"]["distributions"])["max_age_seconds"])
    return _last_upload_us(datetime.fromisoformat(dates["run_created_at"]), datetime.fromisoformat(dates["expires_at"]), age)


def _freshness(policy: PythonDistributionPolicy, run: dict[str, Any], artifact: dict[str, Any]) -> dict[str, str]:
    values = {"run_created_at": run.get("created_at"), "artifact_created_at": artifact.get("created_at"), "expires_at": artifact.get("expires_at")}
    dates = {}
    validated: dict[str, str] = {}
    for key, value in values.items():
        if not isinstance(value, str):
            raise ValueError("Python evidence requires provider creation and expiration timestamps")
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise ValueError("invalid evidence timestamp") from error
        if parsed.tzinfo is None:
            raise ValueError("evidence timestamps require a timezone")
        validated[key] = value
        dates[key] = parsed
    now = datetime.now(UTC)
    if not dates["run_created_at"] <= dates["artifact_created_at"] <= now or (now - _EPOCH) // _MICROSECOND > _last_upload_us(
        dates["run_created_at"], dates["expires_at"], policy.max_age_seconds
    ):
        raise ValueError("Python evidence is stale, expired or has inconsistent timestamps; require a fresh complete push run")
    return validated


def _snapshot(policy: EvidencePolicy, version: str, run: dict[str, Any], read: Callable[[str], Any], pinned: dict[str, Any] | None) -> dict[str, Any]:
    name = f"{policy.artifact_prefix}-{run['id']}-{run['run_attempt']}"
    artifacts = read_pages(read, f"actions/runs/{run['id']}/artifacts", "artifacts")
    matches = [entry for entry in artifacts if entry.get("name") == name]
    if len(matches) != 1:
        raise ValueError("missing or ambiguous evidence artifact; inspect retention and the complete original attempt")
    max_bytes = MAX_BYTES if policy.distributions is None else policy.distributions.max_artifact_bytes
    artifact = artifact_identity(matches[0], run, name, max_bytes=max_bytes, workflow=policy.validation.workflow_name)
    if pinned is not None and artifact != _object(pinned.get("artifact")):
        raise ValueError("approved artifact identity changed")
    detail = _object(read(f"actions/artifacts/{artifact['id']}"))
    if artifact_identity(detail, run, name, max_bytes=max_bytes, workflow=policy.validation.workflow_name) != artifact:
        raise ValueError("artifact identity changed during verification")
    result = {**_manifest(policy, version, run), "schema": SELECTION_SCHEMA, "jobs": _jobs(policy, run, read, signing=True), "artifact": artifact}
    if policy.distributions is not None:
        result["freshness"] = _freshness(policy.distributions, run, matches[0])
        if _freshness(policy.distributions, run, detail) != result["freshness"]:
            raise ValueError("artifact retention changed during verification")
    return result


def verify_release_evidence(
    policy: EvidencePolicy,
    version: str,
    commit: str,
    read: Callable[[str], Any],
    *,
    expected: bytes | None = None,
    reproduced_archive: Path | None = None,
    reproduced_tools: Mapping[str, str] | None = None,
    distributions: Path | None = None,
    collect_crate: Callable[[bytes], None] | None = None,
    backup: ArtifactBackup | None = None,
    collect_files: MutableMapping[str, bytes] | None = None,
) -> bytes:
    """Verify one exact complete push; return a deterministic JSON approval record.

    Pass the saved bytes as expected after approval: no new run/attempt/artifact
    may replace that selection. Recheck the current workflow, gates, artifact and
    signature on every invocation. Cargo callers may additionally compare a
    credential-free reproduction and its tools before acquiring credentials.
    Source validation never implies byte-identical Cargo publication.
    """
    _commit(commit)
    _version(version)
    if collect_crate is not None and (expected is None or policy.guarantee != "cargo-archive"):
        raise ValueError("crate retention requires the original approved Cargo selection")
    if distributions is not None and policy.guarantee != "python-distributions":
        raise ValueError("distribution inputs require Python distribution evidence")
    if (reproduced_archive is None) != (reproduced_tools is None) or (reproduced_archive is not None and policy.guarantee != "cargo-archive"):
        raise ValueError("Cargo reproduction requires both an archive and tool identities")
    pinned = _object(parse_release_json(expected)) if expected is not None else None
    if pinned is None:
        run = select_main_run(policy.validation, commit, read, attempts=1, interval=0)
    else:
        identity = _object(pinned.get("run"))
        run = _current(policy, commit, _positive(identity.get("id")), _positive(identity.get("run_attempt")), read)
    selected = _snapshot(policy, version, run, read, pinned)
    computed = {"manifest_sha256"}
    if policy.distributions is not None:
        computed.add("files")
    if pinned is not None and deterministic_json({key: value for key, value in pinned.items() if key not in computed}) != deterministic_json(selected):
        raise ValueError("approved evidence policy, source, jobs or run identity changed")
    names = (MANIFEST,)
    if policy.signing_job is not None:
        names += (BUNDLE,)
    if policy.guarantee == "cargo-archive":
        names += (f"{policy.package}-{version}.crate",)
    if policy.distributions is not None:
        names += policy.distributions.filenames(policy.package, version)
    verified_files: dict[str, bytes] = {}
    archive_bytes = None
    with tempfile.TemporaryDirectory(prefix="research-release-evidence-") as temporary:
        directory = Path(temporary) / "retained"
        max_bytes = MAX_BYTES if policy.distributions is None else policy.distributions.max_artifact_bytes
        expanded = MAX_BYTES if policy.distributions is None else policy.distributions.max_distribution_bytes + 2 * MAX_METADATA_BYTES
        download_artifact(
            policy.validation.repository,
            selected["artifact"],
            directory,
            names,
            max_bytes=max_bytes,
            max_expanded_bytes=expanded,
            backup=backup,
        )
        manifest_bytes = _bounded_file(directory / MANIFEST, MAX_METADATA_BYTES)
        document = _object(parse_release_json(manifest_bytes))
        wanted = _manifest(policy, version, run)
        if policy.guarantee in ("signed-source", "python-distributions"):
            wanted["jobs"] = {name: selected["jobs"][name] for name, _ in policy.validation.required_steps}
        if policy.distributions is not None:
            filenames = policy.distributions.filenames(policy.package, version)
            retained = Path(temporary) / "distributions"
            retained.mkdir()
            for name in filenames:
                (directory / name).rename(retained / name)
            wanted["files"] = verify_distributions(
                retained, f"v{version}", package=policy.package, filenames=filenames, max_total_bytes=policy.distributions.max_distribution_bytes
            )
            if collect_files is not None:
                verified_files = {name: _bounded_file(retained / name, policy.distributions.max_distribution_bytes) for name in filenames}
                if {name: hashlib.sha256(data).hexdigest() for name, data in verified_files.items()} != wanted["files"]:
                    raise ValueError("verified distributions changed during retention")
            if (
                distributions is not None
                and verify_distributions(
                    distributions, f"v{version}", package=policy.package, filenames=filenames, max_total_bytes=policy.distributions.max_distribution_bytes
                )
                != wanted["files"]
            ):
                raise ValueError("publication distribution bytes differ from retained validation")
        elif policy.guarantee == "cargo-archive":
            archive = _object(document.get("archive"))
            recorded_tools = _tools(_object(archive.get("tools")))
            digest = verify_cargo_archive(directory / names[-1], policy.package, version, commit, path_in_vcs=policy.path_in_vcs)
            wanted["archive"] = {"file": names[-1], "sha256": digest, "tools": recorded_tools}
            if collect_crate is not None or collect_files is not None:
                archive_bytes = _bounded_file(directory / names[-1], MAX_BYTES)
                if hashlib.sha256(archive_bytes).hexdigest() != digest:
                    raise ValueError("verified archive changed during retention")
                verified_files[names[-1]] = archive_bytes
            if reproduced_archive is not None and reproduced_tools is not None:
                reproduced = verify_cargo_archive(reproduced_archive, policy.package, version, commit, path_in_vcs=policy.path_in_vcs)
                if reproduced != digest or _tools(reproduced_tools) != recorded_tools:
                    raise ValueError("Cargo reproduction bytes or tools differ from retained validation")
        if deterministic_json(document) != deterministic_json(wanted):
            raise ValueError("retained evidence differs from current exact source, policy, archive or job identities")
        if policy.signing_job is not None:
            if policy.distributions is not None:
                _bounded_file(directory / BUNDLE, MAX_METADATA_BYTES)
            verify_attestation(
                directory / MANIFEST,
                directory / BUNDLE,
                commit,
                policy.validation.workflow,
                f"refs/heads/{policy.validation.branch}",
                run["id"],
                run["run_attempt"],
                repository=policy.validation.repository,
            )
        current = _current(policy, commit, run["id"], run["run_attempt"], read)
        if _snapshot(policy, version, current, read, selected) != selected:
            raise ValueError("evidence changed during verification")
        selected["manifest_sha256"] = hashlib.sha256(manifest_bytes).hexdigest()
        if policy.distributions is not None:
            selected["files"] = wanted["files"]
    if pinned is not None and deterministic_json(pinned) != deterministic_json(selected):
        raise ValueError("approved evidence manifest changed")
    if collect_crate is not None and archive_bytes is not None:
        collect_crate(archive_bytes)
    if collect_files is not None:
        collect_files.update(verified_files)
    return deterministic_json(selected)
