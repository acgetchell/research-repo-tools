"""Authenticate a selected published-release event and its reviewed Cargo candidate."""

import re
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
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
    _validate_jobs,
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


@dataclass(frozen=True, slots=True)
class _RecoveredEvent:
    run: int
    attempt: int
    recovery: str


def _event_workflow(policy: PublishedEventPolicy, target: ReleaseTarget, read: Callable[[str], Any], *, recovery: bool = False) -> tuple[str, int]:
    validation = policy.validation
    if validation.repository != target.repository:
        raise ValueError("published event policy and captured target repositories differ")
    blob, definition = _workflow_definition(validation.workflow, target.commit, read)
    path = Path(validation.workflow)
    document = _document(path, definition.decode("utf-8"))
    if recovery:
        title = document.get("run-name")
        expected = policy.display_title.replace("{tag}", "${{ github.event.release.tag_name }}").replace("{release_id}", "${{ github.event.release.id }}")
        if "{release_id}" not in policy.display_title or not isinstance(title, ScalarNode) or title.value != expected:
            raise ValueError("recovery requires a workflow run-name bound to the original event release ID")
    trigger = document.get("on")
    release = _mapping(trigger, path).get("release") if trigger is not None else None
    types = _mapping(release, path).get("types") if release is not None else None
    if not isinstance(types, SequenceNode) or len(types.value) != 1 or not isinstance(types.value[0], ScalarNode) or types.value[0].value != "published":
        raise ValueError("selected workflow must require the published release event")
    workflow = _object(read(f"actions/workflows/{PurePosixPath(validation.workflow).name}"), "published workflow")
    return blob, _workflow_identity(validation.workflow, validation.workflow_name, workflow)


def _event_run(policy: PublishedEventPolicy, target: ReleaseTarget, workflow_id: int, run: dict[str, Any], identifier: int, attempt: int) -> int:
    validation = policy.validation
    repository = _object(run.get("repository"), "release run repository")
    head = _object(run.get("head_repository"), "release run head repository")
    repository_id = _integer(repository.get("id"), "release repository ID")
    if (
        repository.get("full_name") != target.repository
        or head.get("full_name") != target.repository
        or _integer(head.get("id"), "release head repository ID") != repository_id
        or _integer(run.get("id"), "published run ID") != identifier
        or _integer(run.get("run_attempt"), "published run attempt") != attempt
        or _integer(run.get("workflow_id"), "published workflow ID") != workflow_id
        or run.get("event") != "release"
        or run.get("head_sha") != target.commit
        or run.get("head_branch") != target.tag
        or run.get("path") not in (validation.workflow, f"{validation.workflow}@{target.tag}", f"{validation.workflow}@refs/tags/{target.tag}")
        or run.get("status") != "completed"
        or run.get("display_title") != policy.display_title.replace("{tag}", target.tag).replace("{release_id}", str(target.release_id))
    ):
        raise ValueError("published event run differs from the selected workflow, release or attempt")
    return repository_id


def _failed_event(
    policy: PublishedEventPolicy, target: ReleaseTarget, identifier: int, read: Callable[[str], Any]
) -> tuple[_RecoveredEvent, int, dict[str, object] | None]:
    """Bind the failed first attempt to its release even after a completed rerun."""
    identifier = _integer(identifier, "original published run ID")
    blob, workflow_id = _event_workflow(policy, target, read, recovery=True)
    current = _object(read(f"actions/runs/{identifier}"), "current published event")
    attempt = _integer(current.get("run_attempt"), "current published attempt")
    repo_id = _event_run(policy, target, workflow_id, current, identifier, attempt)
    original = current if attempt == 1 else _object(read(f"actions/runs/{identifier}/attempts/1"), "original published event")
    if _event_run(policy, target, workflow_id, original, identifier, 1) != repo_id or original.get("conclusion") != "failure":
        raise ValueError("recovery requires the original failed published event")
    history = read_pages(read, f"actions/workflows/{workflow_id}/runs?event=release&head_sha={target.commit}", "workflow_runs")
    matches = [item for item in history if item.get("head_branch") == target.tag and item.get("display_title") == original["display_title"]]
    if len(matches) != 1 or _integer(matches[0].get("id"), "historical release run ID") != identifier:
        raise ValueError("expected one original published event for the immutable release")
    validate, retain = "Verify published release", "Retain published release receipt"
    job = "published-release"
    steps = dict(policy.validation.required_steps).get(job, ())
    if not {validate, retain} <= set(steps):
        raise ValueError("recovery requires the published verification and receipt retention gates")
    jobs = read_pages(read, f"actions/runs/{identifier}/attempts/1/jobs", "jobs")
    matching_jobs = [item for item in jobs if item.get("name") == job]
    if len(matching_jobs) != 1 or not isinstance(job_steps := matching_jobs[0].get("steps"), list) or any(not isinstance(s, dict) for s in job_steps):
        raise ValueError("missing or ambiguous original published verification steps")
    # The two positive histories differ in exactly where the job stopped.
    verified = any(step.get("name") == validate and step.get("conclusion") == "success" for step in job_steps)
    required = _validate_jobs(
        policy.validation.required_steps,
        policy.validation.runner_labels,
        original,
        jobs,
        recovery="Inspect the original published event; require a setup failure or a failed upload after successful verification.",
        job_conclusions={job: "failure"},
        step_conclusions={(job, validate): "success" if verified else "skipped", (job, retain): "failure" if verified else "skipped"},
    )
    verify_index = next(index for index, step in enumerate(job_steps) if step.get("name") == validate)
    retain_index = next(index for index, step in enumerate(job_steps) if step.get("name") == retain)
    if retain_index <= verify_index:
        raise ValueError("receipt retention must follow the published verification step")
    if verified:
        others = [step for step in job_steps if step.get("name") != retain] + [item for item in jobs if item.get("name") != job]
        if any(item.get("status") != "completed" or item.get("conclusion") not in ("success", "skipped") for item in others):
            raise ValueError("published receipt retention must be the only failed step")
    elif not any(step.get("status") == "completed" and step.get("conclusion") == "failure" for step in job_steps[:verify_index]):
        raise ValueError("missing failed setup step before published verification")
    name = f"{policy.artifact_prefix}-{identifier}-1"
    matches = [item for item in read_pages(read, f"actions/runs/{identifier}/artifacts", "artifacts") if item.get("name") == name]
    if len(matches) > 1 or (matches and not verified):
        raise ValueError("original receipt artifact conflicts with recovery")
    artifact = None
    receipt = None
    if matches:
        artifact = artifact_identity(matches[0], original, name, max_bytes=_RECEIPT_LIMIT)
        detail = artifact_identity(read(f"actions/artifacts/{artifact['id']}"), original, name, max_bytes=_RECEIPT_LIMIT)
        if detail != artifact:
            raise ValueError("original receipt changed during retention recovery")
        receipt = _read_event_receipt(policy, target, identifier, 1, artifact)
    latest = _object(read(f"actions/runs/{identifier}"), "current published event")
    if _event_run(policy, target, workflow_id, latest, identifier, attempt) != repo_id or latest.get("conclusion") != current.get("conclusion"):
        raise ValueError("published event changed during recovery")
    record = {
        "target": asdict(target),
        "repository_id": repo_id,
        "workflow": workflow_id,
        "blob": blob,
        "run": identifier,
        "attempt": 1,
        "title": original["display_title"],
        "jobs": required,
        "steps": job_steps,
    }
    if artifact is not None:
        record["receipt_artifact"] = artifact
    return _RecoveredEvent(identifier, 1, sha256(deterministic_json(record))), attempt, receipt


def _recheck_recovery(
    policy: PublishedEventPolicy, target: ReleaseTarget, selected: _RecoveredEvent, read: Callable[[str], Any]
) -> tuple[dict[str, object] | None, Callable[[], None]]:
    snapshot = _failed_event(policy, target, selected.run, read)
    if snapshot[0] != selected:
        raise ValueError("reconstructed published event differs from the original provider records")

    def recheck() -> None:
        if _failed_event(policy, target, selected.run, read) != snapshot:
            raise ValueError("published event identity changed during recovery")

    return snapshot[2], recheck


def _event_snapshot(
    policy: PublishedEventPolicy, target: ReleaseTarget, selection: PublishedEventSelection, read: Callable[[str], Any]
) -> tuple[str, int, int, dict[str, int], dict[str, Any]]:
    blob, workflow_id = _event_workflow(policy, target, read)
    run = _object(read(f"actions/runs/{selection.run}"), "published event run")
    repository_id = _event_run(policy, target, workflow_id, run, selection.run, selection.attempt)
    if run.get("conclusion") != "success":
        raise ValueError("published event run differs from the successful original attempt")
    jobs = read_pages(read, f"actions/runs/{selection.run}/attempts/{selection.attempt}/jobs", "jobs")
    required = validate_jobs(policy.validation, run, jobs)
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
    receipt = _read_event_receipt(policy, target, selection.run, selection.attempt, snapshot[-1])

    def recheck() -> None:
        if _event_snapshot(policy, target, selection, read) != snapshot:
            raise ValueError("published event identity changed during verification")

    return receipt, recheck


def _read_event_receipt(policy: PublishedEventPolicy, target: ReleaseTarget, run: int, attempt: int, artifact: dict[str, Any]) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="published-event-") as directory:
        destination = Path(directory) / "receipt"
        download_artifact(target.repository, artifact, destination, (policy.receipt_member,), max_bytes=_RECEIPT_LIMIT)
        receipt = _object(parse_release_json((destination / policy.receipt_member).read_bytes()), "published event receipt")
    expected = {
        "repository": target.repository,
        "tag": target.tag,
        "commit": target.commit,
        "release_id": target.release_id,
        "run": str(run),
        "attempt": str(attempt),
    }
    if any(type(receipt.get(key)) is not type(value) or receipt[key] != value for key, value in expected.items()):
        raise ValueError("published event receipt does not identify the independently selected release")

    return receipt


def _event_selection(proof: Mapping[str, object]) -> PublishedEventSelection | _RecoveredEvent:
    if "recovery" in proof:
        if "artifact" in proof or "digest" in proof or _integer(proof.get("attempt"), "attempt") != 1:
            raise ValueError("conflicting original published event selection")
        return _RecoveredEvent(_integer(proof.get("run"), "run"), 1, _digest(proof["recovery"], "original event recovery digest"))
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

    fields = {"recovery"} if "recovery" in proof else {"artifact", "digest"}
    data = _object(dict(proof), "published candidate proof", fields | {"run", "attempt", "transfer", "acquisition", "publication", "acceptance"})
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
    receipt = None
    if isinstance(selection, _RecoveredEvent):
        receipt, recheck_event = _recheck_recovery(event_policy, target, selection, read)
    else:
        receipt, recheck_event = _receive_event(event_policy, target, selection, read)
    crate = f"{package}-{target.tag.removeprefix('v')}.crate"
    accepted_name, policy_name, benchmark_name = (
        _render_asset_name(name, package, target.tag) for name in (event_policy.acceptance_asset, event_policy.policy_asset, event_policy.benchmark_asset)
    )
    digests = {name: digest for name, _, _, digest in release.assets}
    names = {crate, accepted_name, policy_name, benchmark_name}
    if len(names) != 4 or not names <= digests.keys():
        raise ValueError("published candidate is missing distinct benchmark, policy, acceptance or crate assets")
    if acceptance != digests[accepted_name] or (
        receipt is not None and (receipt.get("acceptance_sha256") != acceptance or receipt.get("crate_sha256") != digests[crate])
    ):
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
