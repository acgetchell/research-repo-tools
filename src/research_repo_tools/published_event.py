"""Authenticate a selected published-release event and its reviewed Cargo candidate."""

import re
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any

from yaml.nodes import ScalarNode, SequenceNode

from research_repo_tools.evidence import _digest, _object, deterministic_json, sha256
from research_repo_tools.release_assets import ReleaseTarget, download_release_asset
from research_repo_tools.release_policy import relative_path
from research_repo_tools.release_receipts import _workflow_definition
from research_repo_tools.release_validation import (
    ValidationPolicy,
    _integer,
    _workflow_identity,
    api,
    artifact_identity,
    download_artifact,
    parse_release_json,
    read_pages,
    validate_jobs,
)
from research_repo_tools.workflow_uses import _document, _mapping
lazy from research_repo_tools.config import Config
lazy from research_repo_tools.release_evidence import EvidencePolicy

__all__ = ["PublishedEventPolicy", "PublishedEventSelection", "verify_published_candidate", "verify_published_event"]

_RECEIPT_LIMIT = 65_536


@dataclass(frozen=True, slots=True)
class PublishedEventSelection:
    """Original release-event run and independently selected GitHub artifact identity.

    A later rerun invalidates an existing selection, including one verified before
    the rerun. Verification requires GitHub's current run to remain on attempt one.
    """

    run: int
    attempt: int
    artifact: int
    digest: str

    def __post_init__(self) -> None:
        _integer(self.run, "published event run")
        _integer(self.artifact, "published event artifact")
        if _integer(self.attempt, "published event attempt") != 1:
            raise ValueError("published evidence requires the original release event attempt")
        if not isinstance(self.digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", self.digest) is None:
            raise ValueError("invalid published event artifact SHA-256")


@dataclass(frozen=True, slots=True)
class PublishedEventPolicy:
    """Trusted producer, attempt-specific receipt naming and candidate asset names.

    The artifact is named PREFIX-RUN-ATTEMPT and contains one receipt member.
    The title may use {tag} and {release_id}. Asset names may use {package},
    {tag} and {version}. The full reviewed transfer also binds additional assets.
    """

    validation: ValidationPolicy
    artifact_prefix: str = "published-release"
    receipt_member: str = "published-release.json"
    display_title: str = "Verify published release {tag} (release {release_id})"
    benchmark_asset: str | None = None
    acceptance_asset: str = "acceptance.json"
    policy_asset: str = "policy.json"

    def __post_init__(self) -> None:
        if dict(self.validation.runner_labels).keys() != dict(self.validation.required_steps).keys():
            raise ValueError("every required published-event job needs hosted runner labels")
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", self.artifact_prefix) is None:
            raise ValueError("invalid published-event artifact prefix")
        _filename(self.receipt_member)
        title = self.display_title.replace("{tag}", "v1.0.0").replace("{release_id}", "1")
        if not title.strip() or not title.isprintable() or "{" in title or "}" in title:
            raise ValueError("invalid published-event display title")
        for name in (self.acceptance_asset, self.policy_asset, self.benchmark_asset):
            if name is not None:
                _render_asset_name(name, "package", "v1.0.0")


def _filename(name: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) is None:
        raise ValueError("published evidence requires a portable plain filename")
    return relative_path(name)


def _render_asset_name(template: str, package: str, tag: str) -> str:
    return _filename(template.replace("{package}", package).replace("{tag}", tag).replace("{version}", tag.removeprefix("v")))


def _event_snapshot(
    policy: PublishedEventPolicy, target: ReleaseTarget, selection: PublishedEventSelection, read: Callable[[str], Any]
) -> tuple[str, int, int, dict[str, int], dict[str, Any]]:
    validation = policy.validation
    if validation.repository != target.repository:
        raise ValueError("published event policy and captured target repositories differ")
    blob, definition = _workflow_definition(validation.workflow, target.commit, read)
    path = Path(validation.workflow)
    trigger = _document(path, definition.decode("utf-8")).get("on")
    release = _mapping(trigger, path).get("release") if trigger is not None else None
    types = _mapping(release, path).get("types") if release is not None else None
    if not isinstance(types, SequenceNode) or len(types.value) != 1 or not isinstance(types.value[0], ScalarNode) or types.value[0].value != "published":
        raise ValueError("selected workflow must require the published release event")
    workflow = _object(read(f"actions/workflows/{PurePosixPath(validation.workflow).name}"), "published workflow")
    workflow_id = _workflow_identity(validation.workflow, validation.workflow_name, workflow)
    run = read(f"actions/runs/{selection.run}")
    if not isinstance(run, dict):
        raise ValueError("expected a published event run")
    repository = _object(run.get("repository"), "release run repository")
    head = _object(run.get("head_repository"), "release run head repository")
    repository_id = _integer(repository.get("id"), "release repository ID")
    if (
        repository.get("full_name") != target.repository
        or head.get("full_name") != target.repository
        or _integer(head.get("id"), "release head repository ID") != repository_id
        or _integer(run.get("id"), "published run ID") != selection.run
        or _integer(run.get("run_attempt"), "published run attempt") != selection.attempt
        or _integer(run.get("workflow_id"), "published workflow ID") != workflow_id
        or run.get("event") != "release"
        or run.get("head_sha") != target.commit
        or run.get("head_branch") != target.tag
        or run.get("path") not in (validation.workflow, f"{validation.workflow}@{target.tag}", f"{validation.workflow}@refs/tags/{target.tag}")
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or run.get("display_title") != policy.display_title.replace("{tag}", target.tag).replace("{release_id}", str(target.release_id))
    ):
        raise ValueError("published event run differs from the selected workflow, release or attempt")
    jobs = read_pages(read, f"actions/runs/{selection.run}/attempts/{selection.attempt}/jobs", "jobs")
    required = validate_jobs(validation, run, jobs)
    artifact = artifact_identity(
        read(f"actions/artifacts/{selection.artifact}"), run, f"{policy.artifact_prefix}-{selection.run}-{selection.attempt}", max_bytes=_RECEIPT_LIMIT
    )
    if (artifact["id"], artifact["digest"]) != (selection.artifact, selection.digest):
        raise ValueError("published event receipt artifact differs from the selected ID or digest")
    current = _object(read(f"actions/runs/{selection.run}"), "current published event run")
    if _integer(current.get("id"), "published run ID") != selection.run or _integer(current.get("run_attempt"), "published run attempt") != selection.attempt:
        raise ValueError("published event run differs from the original run or attempt")
    return blob, workflow_id, repository_id, required, artifact


def verify_published_event(
    policy: PublishedEventPolicy, target: ReleaseTarget, selection: PublishedEventSelection, read: Callable[[str], Any]
) -> dict[str, object]:
    """Verify an original event and its downloaded receipt; reject identity changes during retrieval."""
    receipt, recheck = _receive_event(policy, target, selection, read)
    recheck()
    return receipt


def _receive_event(
    policy: PublishedEventPolicy, target: ReleaseTarget, selection: PublishedEventSelection, read: Callable[[str], Any]
) -> tuple[dict[str, object], Callable[[], None]]:
    snapshot = _event_snapshot(policy, target, selection, read)
    with tempfile.TemporaryDirectory(prefix="published-event-") as directory:
        destination = Path(directory) / "receipt"
        download_artifact(target.repository, snapshot[-1], destination, (policy.receipt_member,), max_bytes=_RECEIPT_LIMIT)
        receipt = _object(parse_release_json((destination / policy.receipt_member).read_bytes()), "published event receipt")
    expected = {
        "repository": target.repository,
        "tag": target.tag,
        "commit": target.commit,
        "release_id": target.release_id,
        "run": str(selection.run),
        "attempt": str(selection.attempt),
    }
    if any(type(receipt.get(key)) is not type(value) or receipt[key] != value for key, value in expected.items()):
        raise ValueError("published event receipt does not identify the independently selected release")

    def recheck() -> None:
        if _event_snapshot(policy, target, selection, read) != snapshot:
            raise ValueError("published event identity changed during verification")

    return receipt, recheck


def _event_selection(proof: Mapping[str, object]) -> PublishedEventSelection:
    digest = proof.get("digest")
    if not isinstance(digest, str):
        raise ValueError("invalid published event artifact SHA-256")
    return PublishedEventSelection(
        _integer(proof.get("run"), "run"), _integer(proof.get("attempt"), "attempt"), _integer(proof.get("artifact"), "artifact"), digest
    )


def _reproduced_bytes(path: Path) -> bytes:
    from research_repo_tools.path_identity import RegularFile, observe_paths
    from research_repo_tools.release_evidence import MAX_CRATE_BYTES

    value = observe_paths(path.parent, (path.name,), max_file_bytes=MAX_CRATE_BYTES).observations[0].value
    if not isinstance(value, RegularFile) or not value.content:
        raise ValueError("reproduced Cargo archive must be a nonempty regular file")
    return value.content


def verify_published_candidate(
    config: Config,
    event_policy: PublishedEventPolicy,
    target: ReleaseTarget,
    transfer: bytes,
    proof: Mapping[str, object],
    native_policy: EvidencePolicy,
    *,
    reproduced_archive: Path,
    reproduced_tools: Mapping[str, str],
) -> None:
    """Authenticate a private snapshot of the reproduced crate against the release, event and original acquisition."""
    _verify_published_candidate(
        config, event_policy, target, transfer, proof, native_policy, reproduced_archive=reproduced_archive, reproduced_tools=reproduced_tools
    )


def _verify_published_candidate(
    config: Config,
    event_policy: PublishedEventPolicy,
    target: ReleaseTarget,
    transfer: bytes,
    proof: Mapping[str, object],
    native_policy: EvidencePolicy,
    *,
    reproduced_archive: Path,
    reproduced_tools: Mapping[str, str],
) -> tuple[str, Callable[[], None]]:
    """Return the authenticated crate digest and event recheck for the caller's final assertions."""
    from research_repo_tools.candidate_reuse import parse_candidate_policy, verify_candidate_archive, verify_candidate_release
    from research_repo_tools.release_publishing import _release_assertions, check_release_source
    from research_repo_tools.release_staging import verify_published_inventory

    data = _object(dict(proof), "published candidate proof", {"run", "attempt", "artifact", "digest", "transfer", "acquisition", "publication", "acceptance"})
    selection = _event_selection(data)
    transfer_sha256, acquisition, publication, acceptance = (_digest(data[key], key) for key in ("transfer", "acquisition", "publication", "acceptance"))
    package = native_policy.package
    settings = config.publishing
    if (
        event_policy.benchmark_asset is None
        or native_policy.guarantee != "cargo-archive"
        or native_policy.signing_job is None
        or settings is None
        or (settings.repository, settings.registry, settings.package) != (target.repository, "crates-io", package)
        or native_policy.validation.repository != target.repository
    ):
        raise ValueError("published candidate requires a benchmark asset and signed Cargo evidence for the configured crate and repository")
    read = partial(api, repository=target.repository)
    release = verify_published_inventory(config.root, target, transfer, transfer_sha256=transfer_sha256)
    receipt, recheck_event = _receive_event(event_policy, target, selection, read)
    crate = f"{package}-{target.tag.removeprefix('v')}.crate"
    accepted_name, policy_name, benchmark_name = (
        _render_asset_name(name, package, target.tag) for name in (event_policy.acceptance_asset, event_policy.policy_asset, event_policy.benchmark_asset)
    )
    digests = {name: digest for name, _, _, digest in release.assets}
    names = {crate, accepted_name, policy_name, benchmark_name}
    if len(names) != 4 or not names <= digests.keys():
        raise ValueError("published candidate is missing distinct benchmark, policy, acceptance or crate assets")
    if not (receipt.get("acceptance_sha256") == acceptance == digests[accepted_name] and receipt.get("crate_sha256") == digests[crate]):
        raise ValueError("published event crate or acceptance differs from the reviewed assets")
    with tempfile.TemporaryDirectory(prefix="published-candidate-") as directory:
        work = Path(directory)
        for name in (accepted_name, policy_name, benchmark_name):
            download_release_asset(config.root, target.repository, target.tag, name, work / name, expected_sha256=digests[name])
        accepted = (work / accepted_name).read_bytes()
        policy = parse_candidate_policy((work / policy_name).read_bytes())
        evidence = verify_candidate_archive(work / benchmark_name, policy, accepted, target=target)
        binding = _object(_object(parse_release_json(accepted), "candidate acceptance").get("binding"), "candidate binding")
        archive_bytes = _reproduced_bytes(reproduced_archive)
        snapshot = work / crate
        snapshot.write_bytes(archive_bytes)
        verified = verify_candidate_release(
            config.root,
            evidence,
            policy,
            native_policy,
            read,
            acquisition_sha256=acquisition,
            publication_receipt=deterministic_json(binding.get("publication")),
            publication_sha256=publication,
            expected=accepted,
            reproduced_archive=snapshot,
            reproduced_tools=reproduced_tools,
            dependencies=config.release.published_dependencies,
        )
        reproduced_sha256 = sha256(archive_bytes)
        if verified != accepted or reproduced_sha256 != digests[crate]:
            raise ValueError("reproduced Cargo archive differs from the reviewed published crate")
    check_release_source(config, target.tag, commit=target.commit)
    current = verify_published_inventory(config.root, target, transfer, transfer_sha256=transfer_sha256)
    _release_assertions(config, current, target.tag, draft=False)
    recheck_event()
    return reproduced_sha256, recheck_event
