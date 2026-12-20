"""Accept original signed CI artifact ZIPs for one clean pre-tag release commit."""

import hashlib
import ntpath
import os
import tempfile
from collections.abc import Callable, MutableMapping
from functools import partial
from pathlib import Path
from typing import Any

from research_repo_tools import release_validation
from research_repo_tools._git_checkout import _in_checkout
from research_repo_tools.config import Config
from research_repo_tools.evidence import deterministic_json
from research_repo_tools.files import _directory_target, _regular_or_missing, _sync_directory_tree, _validate_distinct_paths
from research_repo_tools.release_validation import ArtifactBackup, parse_release_json


def handoff_directory(root: Path, repository: str, tag: str) -> Path:
    """Return the tag directory for a GitHub owner and repository, preserving RRT's original handoffs."""
    owner, name = release_validation._repository(repository).lower().split("/")
    # GitHub identifiers can be Windows device names or end with a dot. The
    # escape prefix cannot occur in a validated repository identifier.
    parts = (name,) if f"{owner}/{name}" == release_validation.REPOSITORY else (owner, name)
    components = [f"%{part.encode('ascii').hex()}" if ntpath.isreserved(part) else part for part in parts]
    tag = release_validation._stable_tag(tag)
    checkout = root.resolve(strict=True)
    directory = _directory_target(checkout.parent.joinpath("release-handoffs", *components, tag))
    if _in_checkout(directory, checkout):
        raise ValueError("retain the release handoff outside the release checkout")
    return directory


def acquisition_directory(root: Path, repository: str, tag: str, owner: Path | None = None) -> Path:
    """Locate the original external acquisition for both measurement and acceptance."""
    if owner is None:
        override = os.environ.get("RRT_RELEASE_ACQUISITION")
        owner = handoff_directory(root, repository, tag) / "acquisition" if override is None else Path(override)
        if not owner.is_absolute():
            raise ValueError("RRT_RELEASE_ACQUISITION must identify the original absolute acquisition directory")
    target = _directory_target(owner.absolute())
    _validate_distinct_paths((root, target))
    return target


def evidence_directory(root: Path, repository: str, tag: str, commit: str) -> Path:
    """Return the external commit-specific directory shared by acceptance and staging."""
    return _directory_target(handoff_directory(root, repository, tag) / release_validation._commit(commit) / "evidence")


def _record(path: Path) -> bytes:
    if path.is_symlink() or path.is_junction() or not path.is_file():
        raise ValueError(f"incomplete or invalid accepted release evidence: {path}")
    with path.open("rb") as stream:
        data = stream.read(release_validation.MAX_BYTES + 1)
    if len(data) > release_validation.MAX_BYTES:
        raise ValueError("accepted release evidence record exceeds the size limit")
    return data


def _accept(
    directory: Path,
    verify: Callable[[ArtifactBackup, bytes | None], bytes],
    *,
    require_saved: bool,
) -> bytes:
    """Verify all files before publishing the complete, nonempty directory in one rename."""

    def verify_directory(path: Path, *, replay: bool) -> bytes:
        original = _record(path / "selection.json") if replay else None
        selection = verify(ArtifactBackup(path, replay=replay), original)
        record = parse_release_json(selection)
        artifacts = [record["artifact"]]
        if "evidence_artifact" in record:
            artifacts.append(record["evidence_artifact"])
        archives = {f"{artifact['id']}.zip": artifact["digest"] for artifact in artifacts}
        acceptance = deterministic_json(
            {
                "schema": "research-repo-tools/pre-tag-acceptance/v1",
                "selection_sha256": hashlib.sha256(selection).hexdigest(),
                "archives": archives,
            }
        )
        if replay:
            if selection != original or _record(path / "acceptance.json") != acceptance:
                raise ValueError("accepted release evidence differs from the verified original selection")
        else:
            (path / "selection.json").write_bytes(selection)
            (path / "acceptance.json").write_bytes(acceptance)
        if {entry.name for entry in path.iterdir()} != {"selection.json", "acceptance.json", *archives}:
            raise ValueError("pre-tag backup differs from the complete verified file inventory")
        return selection

    if directory.exists():
        return verify_directory(directory, replay=True)
    if require_saved:
        raise ValueError(f"missing accepted pre-tag evidence at {directory}; run just release-evidence on the clean release commit")
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".pre-tag-", dir=directory.parent) as temporary:
        candidate = Path(temporary) / "evidence"
        candidate.mkdir()
        result = verify_directory(candidate, replay=False)
        _sync_directory_tree(candidate)
        if _directory_target(directory) != directory:
            raise ValueError("pre-tag evidence destination changed")
        try:
            # POSIX rename can replace an empty directory. Replay any generation
            # already visible here. Manual restoration must serialize with acceptance.
            if directory.exists():
                raise FileExistsError(f"pre-tag evidence destination appeared during verification: {directory}")
            candidate.rename(directory)
        except OSError as rename_error:
            # Concurrent acceptance may win the rename. Only identical verified
            # contents in that immutable, nonempty directory constitute success.
            if not directory.is_dir():
                raise
            try:
                matches = _directory_target(directory) == directory and verify_directory(directory, replay=True) == result
            except Exception as replay_error:
                replay_error.add_note(f"Could not publish pre-tag evidence to {directory}: {rename_error}")
                raise
            if not matches:
                raise
        return result


def _distribution_selection(proof: dict[str, Any]) -> bytes:
    """Serialize the authenticated split-artifact selection identically for acceptance and promotion."""
    return deterministic_json(
        {
            **release_validation._object(parse_release_json(proof["manifest"]), "signed distribution manifest"),
            "tag": proof["tag"],
            "commit": proof["commit"],
            "evidence_artifact": proof["evidence_artifact"],
            "signer": {"repository": release_validation.REPOSITORY, "workflow": release_validation.POLICY.workflow, "ref": "refs/heads/main"},
        }
    )


def accept_distribution_evidence(root: Path, *, require_saved: bool = False) -> tuple[Path, bytes]:
    """Verify and retain RRT's signed manifest ZIP and its separate distribution ZIP."""
    tag, commit = release_validation._checkout_identity(root)
    directory = evidence_directory(root, release_validation.REPOSITORY, tag, commit)

    def verify(backup: ArtifactBackup, expected: bytes | None) -> bytes:
        with tempfile.TemporaryDirectory() as temporary:
            proof = release_validation._retrieve_evidence(
                tag,
                commit,
                Path(temporary) / "dist",
                attempts=1,
                interval=0,
                backup=backup,
                expected=None if expected is None else release_validation._object(parse_release_json(expected), "original pre-tag selection"),
            )
        if release_validation._checkout_identity(root) != (tag, commit):
            raise ValueError("checkout changed during pre-tag evidence verification")
        return _distribution_selection(proof)

    return directory, _accept(directory, verify, require_saved=require_saved)


def accept_native_evidence(
    settings: Config, configuration: Path | None = None, *, require_saved: bool = False, collect_files: MutableMapping[str, bytes] | None = None
) -> tuple[Path, bytes]:
    """Accept or revalidate a consumer's signed native selection on the exact clean checkout."""
    from research_repo_tools._dependency_observation import DependencyOperation
    from research_repo_tools.measurement import resolve_revision
    from research_repo_tools.release_evidence import verify_release_evidence
    from research_repo_tools.release_interfaces import _checkout, _native_policy_bytes, _parse_evidence_policy, _registry_evidence_policy
    from research_repo_tools.release_metadata import read_package_info
    from research_repo_tools.release_workflow import _NATIVE, _configuration, accept_benchmarks

    configured = _configuration(settings).get("native-policy", _NATIVE)
    if configuration is not None and settings.path(configuration).resolve() != settings.path(configured).resolve():
        raise ValueError(f"pre-tag evidence requires the configured native policy {configured}; select a custom native-policy in tooling/release-workflow.toml")

    original = _native_policy_bytes(settings.root, configured)
    policy = _registry_evidence_policy(settings, _parse_evidence_policy(original))
    version = read_package_info(settings.root / policy.path_in_vcs, kind=policy.package_kind, checkout=settings.root).version
    commit = resolve_revision(settings.root, "HEAD")
    tag = f"v{version}"
    directory = evidence_directory(settings.root, policy.validation.repository, tag, commit)
    dependencies = DependencyOperation(settings.root, settings.release.published_dependencies)
    verified_files: dict[str, bytes] = {}

    def observe() -> None:
        _checkout(settings.root, policy.package, version, commit, path_in_vcs=policy.path_in_vcs, package_kind=policy.package_kind)
        if _configuration(settings).get("native-policy", _NATIVE) != configured or _native_policy_bytes(settings.root, configured) != original:
            raise ValueError("pre-tag evidence policy changed")
        dependencies.verify()

    def verify(backup: ArtifactBackup, expected: bytes | None) -> bytes:
        observe()
        selected = verify_release_evidence(
            policy,
            version,
            commit,
            partial(release_validation.api, repository=policy.validation.repository),
            expected=expected,
            backup=backup,
            collect_files=verified_files if collect_files is not None else None,
        )
        observe()
        return selected

    selection = _accept(directory, verify, require_saved=require_saved)
    accept_benchmarks(settings, tag, commit, selection, require_saved=require_saved)
    if collect_files is not None:
        collect_files.update(verified_files)
    return directory, selection


def require_candidate_acceptance(settings: Config, tag: str, commit: str, acceptance: Path) -> None:
    """Assert the reviewed candidate path without replaying or writing evidence during preview."""
    from research_repo_tools.release_workflow import _configuration

    if settings.publishing is None:
        raise ValueError("--acceptance requires a configured publishing repository")
    repository = settings.publishing.repository
    expected = evidence_directory(settings.root, repository, tag, commit).parent / "acceptance.json"
    requested = settings.path(acceptance)
    if not _regular_or_missing(requested) or not requested.is_file() or requested.resolve(strict=True) != expected or not requested.samefile(expected):
        raise ValueError(f"--acceptance must name the reviewed candidate acceptance at {expected}")
    if repository == release_validation.REPOSITORY or "benchmark-asset" not in _configuration(settings, commit=commit):
        raise ValueError("--acceptance requires a configured benchmark candidate for this release")


def require_tag_evidence(settings: Config, tag: str, commit: str | None) -> str:
    """Recheck the saved evidence for the reviewed tag target immediately before creating it."""
    from research_repo_tools.measurement import resolve_revision

    assert settings.publishing is not None
    reviewed = resolve_revision(settings.root, "HEAD")
    if commit is not None and commit != reviewed:
        raise ValueError("requested tag commit differs from the reviewed checkout")
    if settings.publishing.repository == release_validation.REPOSITORY:
        directory, _ = accept_distribution_evidence(settings.root, require_saved=True)
    else:
        directory, _ = accept_native_evidence(settings, require_saved=True)
    if directory != evidence_directory(settings.root, settings.publishing.repository, tag, reviewed):
        raise ValueError("accepted pre-tag evidence belongs to another repository, tag or commit")
    return reviewed
