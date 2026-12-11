"""Dispatch one reviewed registry deployment and recover its original approval run."""

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from contextlib import nullcontext, redirect_stdout
from dataclasses import asdict
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

from research_repo_tools._diagnostics import format_exception_diagnostics, workflow_diagnostic
from research_repo_tools.config import Config
from research_repo_tools.evidence import _digest, _object, deterministic_json, sha256
from research_repo_tools.files import _publish_new_file, publish_directory
from research_repo_tools.process import ExecutableNotFoundError, run_command_bytes, run_safe_command
from research_repo_tools.published_event import (
    PublishedEventPolicy,
    PublishedEventSelection,
    _event_selection,
    _failed_event,
    _receive_event,
    _recheck_recovery,
    _RecoveredEvent,
    _reproduced_bytes,
    _verify_published_candidate,
    verify_published_event,
)
from research_repo_tools.registry import lookup_version
from research_repo_tools.release_assets import GitHubRelease, ReleaseTarget, _sha, parse_release_target
from research_repo_tools.release_backup import acquisition_directory
from research_repo_tools.release_publishing import _compare_crate, _settings, check_reviewed_release, validate_event
from research_repo_tools.release_staging import _check_existing_assets, _read, verify_published_inventory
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
)
from research_repo_tools.release_workflow import _configuration, _digest_file, _retain, _runner_value, _verify

__all__: list[str] = []


def _policy(settings: Config, commit: str) -> PublishedEventPolicy:
    from research_repo_tools.release_interfaces import load_published_event_policy

    config = _configuration(settings, commit=commit)
    publishing = _settings(settings)
    if "event-policy" in config:
        policy = load_published_event_policy(settings.path(config["event-policy"]))
        if (policy.validation.repository, policy.benchmark_asset, policy.acceptance_asset, policy.policy_asset) != (
            publishing.repository,
            config.get("benchmark-asset"),
            "acceptance.json",
            "policy.json",
        ):
            raise ValueError("published event policy differs from the repository and assets staged by this workflow")
        return policy
    validation = ValidationPolicy(
        publishing.repository,
        ".github/workflows/verify-release.yml",
        "Verify published GitHub release",
        (("published-release", ("Verify published release", "Retain published release receipt")),),
        runner_labels=(("published-release", ("ubuntu-24.04",)),),
    )
    return PublishedEventPolicy(validation, benchmark_asset=config.get("benchmark-asset"))


def _registry_workflow(settings: Config, commit: str) -> str:
    """Return the filename registered by the consumer's trusted publisher."""
    default = "publish-crates.yml" if _settings(settings).registry_destination == "crates-io" else "publish.yml"
    return Path(_configuration(settings, commit=commit).get("registry-workflow", default)).name


def _name(settings: Config) -> str:
    return "crates.io" if _settings(settings).registry == "crates-io" else "PyPI"


def _runs(target: ReleaseTarget, workflow: str, event: str, title: str) -> list[dict[str, Any]]:
    read = partial(api, repository=target.repository)
    runs = read_pages(read, f"actions/workflows/{workflow}/runs?event={event}&head_sha={target.commit}", "workflow_runs")
    return [run for run in runs if run.get("display_title") == title]


def _selection(policy: PublishedEventPolicy, target: ReleaseTarget) -> PublishedEventSelection:
    title = policy.display_title.replace("{tag}", target.tag).replace("{release_id}", str(target.release_id))
    workflow = Path(policy.validation.workflow).name
    runs = [run for run in _runs(target, workflow, "release", title) if run.get("head_branch") == target.tag]
    if len(runs) != 1:
        raise ValueError(
            f"expected one original published-release event; wait for {policy.validation.workflow_name} in Step 2.5, then rerun just release-upload"
        )
    run = _integer(runs[0].get("id"), "run ID")
    attempt = _integer(runs[0].get("run_attempt"), "attempt")
    read = partial(api, repository=target.repository)
    assets = read_pages(read, f"actions/runs/{run}/artifacts", "artifacts")
    matches = [a for a in assets if a.get("name") == f"{policy.artifact_prefix}-{run}-{attempt}"]
    if len(matches) != 1:
        raise ValueError(
            f"expected one original published-event receipt artifact; wait for {policy.validation.workflow_name} in Step 2.5, then rerun just release-upload"
        )
    artifact = matches[0]
    selected = _event_selection({"run": run, "attempt": attempt, "artifact": artifact.get("id"), "digest": artifact.get("digest")})
    assert isinstance(selected, PublishedEventSelection)
    verify_published_event(policy, target, selected, read)
    return selected


def _history(settings: Config, target: ReleaseTarget, title: str) -> list[dict[str, Any]]:
    from yaml.nodes import ScalarNode

    from research_repo_tools.workflow_uses import _document

    workflow = _registry_workflow(settings, target.commit)
    relative = f".github/workflows/{workflow}"
    path = settings.path(relative)
    name = _document(path, _read(path, 1024 * 1024).decode("utf-8")).get("name")
    if not isinstance(name, ScalarNode) or name.tag != "tag:yaml.org,2002:str" or not name.value.strip():
        raise ValueError(f"{relative} must declare a registry workflow display name")
    workflow_id = _workflow_identity(relative, name.value, api(f"actions/workflows/{workflow}", repository=target.repository))
    history = _runs(target, workflow, "workflow_dispatch", title)
    for run in history:
        repo = _object(run.get("repository"), "dispatch repository")
        head_repo = _object(run.get("head_repository"), "dispatch head repository")
        if (
            run.get("event") != "workflow_dispatch"
            or run.get("head_branch") != target.tag
            or run.get("head_sha") != target.commit
            or _integer(run.get("workflow_id"), "dispatch workflow ID") != workflow_id
            or repo.get("full_name") != target.repository
            or head_repo.get("full_name") != target.repository
            or _integer(head_repo.get("id"), "dispatch head repository ID") != _integer(repo.get("id"), "dispatch repository ID")
        ):
            raise ValueError("registry dispatch history conflicts with the reviewed release")
        _integer(run.get("id"), "dispatch ID")
        _dispatch_attempt(run.get("run_attempt"))
    if len({run["id"] for run in history}) != len(history):
        raise ValueError("duplicate registry dispatch run IDs")
    return sorted(history, key=lambda run: run["id"])


def _dispatch_attempt(value: object) -> int:
    attempt = _integer(value, "dispatch attempt")
    # Actions permits up to 50 reruns after the original attempt.
    if attempt > 51:
        raise ValueError("unexpected registry dispatch attempt")
    return attempt


def _runner_number(name: str) -> int:
    value = os.environ.get(name, "")
    if not 1 <= len(value) <= 19 or not value.isascii() or not value.isdecimal() or value.startswith("0"):
        raise ValueError(f"invalid registry dispatch {name}")
    return int(value)


def _completed_dispatch_jobs(target: ReleaseTarget, run_id: int, attempt: int) -> list[dict[str, Any]]:
    jobs = read_pages(partial(api, repository=target.repository), f"actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs")
    if any(
        (_integer(job.get("run_id"), "job run ID"), _integer(job.get("run_attempt"), "job attempt"), job.get("status")) != (run_id, attempt, "completed")
        for job in jobs
    ):
        raise ValueError("incomplete registry dispatch job history")
    return jobs


def _retryable(target: ReleaseTarget, history: list[dict[str, Any]], failed_run: int) -> None:
    if not history or history[-1]["id"] != failed_run:
        raise ValueError("recovery requires the latest failed dispatch ID")
    for run in history:
        if (run.get("status"), run.get("conclusion")) != ("completed", "failure"):
            raise ValueError("inspect the existing registry run before attempting another dispatch")
        for attempt in range(1, run["run_attempt"] + 1):
            jobs = _completed_dispatch_jobs(target, run["id"], attempt)
            for name, required in (("verify", "failure"), ("publish", "skipped")):
                if [job.get("conclusion") for job in jobs if job.get("name") == name] != [required]:
                    raise ValueError(f"registry recovery requires exactly one {name} job with conclusion {required} in run {run['id']} attempt {attempt}")


def _active_dispatch(run: dict[str, Any]) -> bool:
    return run.get("status") in ("requested", "queued", "pending", "waiting", "in_progress") and run.get("conclusion") is None


def _require_registry_rerun(target: ReleaseTarget, history: list[dict[str, Any]], run_id: int, attempt: int) -> None:
    if not history or (history[-1]["id"], history[-1]["run_attempt"]) != (run_id, attempt) or not _active_dispatch(history[-1]):
        raise ValueError("recovery requires the latest active registry dispatch and its current attempt")
    if len(history) > 1:
        _retryable(target, history[:-1], history[-2]["id"])
    stopped_publisher = False
    stopped = (["failure"], ["cancelled"], ["timed_out"])
    for prior in range(1, attempt):
        jobs = _completed_dispatch_jobs(target, run_id, prior)
        verify = [job.get("conclusion") for job in jobs if job.get("name") == "verify"]
        publish = [job.get("conclusion") for job in jobs if job.get("name") == "publish"]
        if verify == ["success"] and publish in stopped:
            stopped_publisher = True
        elif stopped_publisher and not verify and (publish in stopped or publish == ["skipped"]):
            # A failed-jobs-only rerun can omit verify and stop at the publisher's attempt guard.
            continue
        elif verify not in stopped or publish != ["skipped"]:
            raise ValueError(f"same-run registry recovery requires a stopped publisher and unambiguous job history for attempt {prior}")
    if not stopped_publisher:
        raise ValueError("same-run registry recovery requires a stopped publisher in the original dispatch")
    current = _current_dispatch(target, history[-1], "registry rerun no longer matches the latest active registry dispatch")
    if not _active_dispatch(current):
        raise ValueError("recovery requires the latest active registry dispatch and its current attempt")


def _require_dispatch_capacity(inputs: dict[str, str]) -> None:
    # Measure the serialized inputs exactly as they will appear in the POST.
    serialized = json.dumps(inputs, ensure_ascii=False, separators=(",", ":"))
    if len(serialized) > 65_535:
        raise ValueError("workflow dispatch inputs exceed GitHub's 65,535-character limit")


def _remove_unsent_claim(claim: Path, error: ExecutableNotFoundError) -> None:
    # Executable discovery failed before a child existed or any bytes were sent.
    try:
        claim.unlink(missing_ok=True)
    except OSError as cleanup:
        raise ValueError(f"No workflow request was sent ({error}). Could not remove its claim at {claim}: {cleanup}") from error


def _dispatch(settings: Config, target: ReleaseTarget, workflow: str, inputs: dict[str, str], journal: Path) -> None:
    _require_dispatch_capacity(inputs)
    request = json.dumps({"ref": target.tag, "inputs": inputs}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    # Claim before sending. An interrupted request may already have launched a run.
    # Reconcile the provider history before an operator clears a failed claim.
    try:
        _publish_new_file(journal, request)
    except FileExistsError:
        raise ValueError(f"dispatch outcome is uncertain; inspect workflow history and the original request at {journal}") from None
    try:
        response = run_command_bytes(
            "gh",
            [
                "api",
                "--method",
                "POST",
                "-H",
                "X-GitHub-Api-Version: 2026-03-10",
                f"repos/{target.repository}/actions/workflows/{workflow}/dispatches",
                "--input",
                "-",
            ],
            input=request,
            cwd=settings.root,
        )
    except ExecutableNotFoundError as error:
        _remove_unsent_claim(journal, error)
        raise
    except (subprocess.SubprocessError, OSError) as error:
        diagnostic = workflow_diagnostic(format_exception_diagnostics(error), single_line=True)
        raise ValueError(f"dispatch outcome is uncertain; inspect the original workflow run before retrying the request at {journal}: {diagnostic}") from error
    try:
        document = _object(parse_release_json(response.stdout), "workflow dispatch response")
        run = _integer(document.get("workflow_run_id"), "dispatched workflow run ID")
    except ValueError as error:
        raise ValueError(f"dispatch outcome is uncertain; no valid run ID was returned for the request at {journal}") from error
    try:
        _retain(journal.with_suffix(".run.json"), deterministic_json({"run": run, "request_sha256": sha256(request)}))
    except (OSError, ValueError) as error:
        raise ValueError(f"GitHub accepted workflow run {run}, but its receipt could not be saved for {journal}: {error}") from error
    print(f"Dispatched {workflow} for {target.tag} at https://github.com/{target.repository}/actions/runs/{run}")


def _benchmark_inputs(target: ReleaseTarget, transfer: bytes) -> dict[str, str]:
    return {"tag": target.tag, "transfer": transfer.decode("utf-8"), "digest": sha256(transfer)}


def _benchmark_run(target: ReleaseTarget, workflow: str, identifier: int, *, attempt: int | None = 1, historical: bool = False) -> dict[str, Any]:
    endpoint = f"actions/runs/{identifier}" + (f"/attempts/{attempt}" if historical else "")
    run = _object(api(endpoint, repository=target.repository), "original benchmark run")
    observed_attempt = _dispatch_attempt(run.get("run_attempt"))
    path = f".github/workflows/{workflow}"
    if (
        _integer(run.get("id"), "benchmark run ID") != identifier
        or (attempt is not None and observed_attempt != attempt)
        or run.get("event") != "workflow_dispatch"
        or run.get("head_sha") != target.commit
        or run.get("head_branch") != target.tag
        or run.get("path") not in (path, f"{path}@{target.tag}", f"{path}@refs/tags/{target.tag}")
        or _object(run.get("repository"), "benchmark run repository").get("full_name") != target.repository
    ):
        raise ValueError("benchmark workflow run differs from the original dispatch")
    return run


def _benchmark_request(journal: Path, target: ReleaseTarget, inputs: dict[str, str]) -> bytes:
    request = _read(journal, 1024 * 1024)
    if parse_release_json(request) != {"ref": target.tag, "inputs": inputs}:
        raise ValueError(f"benchmark dispatch outcome is uncertain; reconcile the original run with the request at {journal}")
    return request


def _benchmark_run_id(receipt: Path, request: bytes) -> int:
    saved = _object(parse_release_json(_read(receipt, 1024)), "benchmark dispatch receipt", {"run", "request_sha256"})
    if saved["request_sha256"] != sha256(request):
        raise ValueError("benchmark dispatch receipt differs from the retained request")
    return _integer(saved["run"], "original benchmark dispatch ID")


def benchmarks(
    settings: Config, target: ReleaseTarget, state: Path, config: dict[str, str], *, recover_run: int | None = None, resume_fetch: int | None = None
) -> None:
    """Dispatch the configured benchmark workflow or reconcile its existing request with the original provider run.

    Keep the request and run receipt in state so retrying can reuse the dispatch.
    """
    if "benchmark-workflow" not in config:
        if recover_run is not None or resume_fetch is not None:
            raise ValueError("no benchmark workflow is configured for receipt recovery")
        print("This release has no benchmark attachment.")
        return
    workflow = config["benchmark-workflow"]
    transfer = _read(state / "transfer.json", 1024 * 1024)
    inputs = _benchmark_inputs(target, transfer)
    journal = state / "benchmark-dispatch.json"
    receipt = journal.with_suffix(".run.json")
    if not journal.exists(follow_symlinks=False):
        if recover_run is not None or resume_fetch is not None or receipt.exists(follow_symlinks=False):
            raise ValueError(f"benchmark recovery requires the original request at {journal}")
        _dispatch(settings, target, workflow, inputs, journal)
        return
    request = _benchmark_request(journal, target, inputs)
    if receipt.is_file():
        identifier = _benchmark_run_id(receipt, request)
        if recover_run not in (None, identifier):
            raise ValueError("benchmark dispatch receipt differs from the selected run")
        if resume_fetch is not None:
            if resume_fetch != identifier:
                raise ValueError("benchmark recovery must select the original dispatch ID")
            _resume_benchmark(settings, target, state, workflow, inputs, identifier)
            return
        if (state / "benchmark-recovery-2.json").exists():
            _benchmark_recovery(target, workflow, identifier, inputs, state=state)
        else:
            _benchmark_run(target, workflow, identifier)
    else:
        if recover_run is None:
            raise ValueError(f"benchmark dispatch outcome is uncertain; identify the original run for {journal} and use --recover-run RUN_ID")
        identifier = _integer(recover_run, "original benchmark dispatch ID")
        run = _benchmark_run(target, workflow, identifier)
        history = read_pages(
            partial(api, repository=target.repository),
            f"actions/workflows/{workflow}/runs?event=workflow_dispatch&branch={target.tag}&head_sha={target.commit}",
            "workflow_runs",
        )
        if [_integer(candidate.get("id"), "benchmark run ID") for candidate in history] != [identifier]:
            raise ValueError("ambiguous original benchmark dispatch; reconcile the workflow history or restore the original response")
        _recover_dispatch_receipt(target, run, inputs, kind="benchmark")
        if _read(journal, 1024 * 1024) != request or _read(state / "transfer.json", 1024 * 1024) != transfer:
            raise ValueError("benchmark request or transfer changed during receipt recovery")
        _retain(receipt, deterministic_json({"run": identifier, "request_sha256": sha256(request)}))
    print(f"Inspect the original benchmark run at https://github.com/{target.repository}/actions/runs/{identifier}")


_RETAIN = "Retain original benchmark dispatch inputs"
_RETRIEVE = "Retrieve exact independently selected draft assets"
_UPLOAD = "Upload inert candidate input"
_VERIFY = "Verify original acquisition and full frozen acceptance"
_CONFIRM = "Confirm live draft inventory"
_TRANSIENT = "Confirm exhausted GitHub read retries"


def _failed_fetch(target: ReleaseTarget, workflow: str, inputs: dict[str, str], identifier: int, attempt: int, workflow_id: int) -> bytes:
    run = _benchmark_run(target, workflow, identifier, attempt=attempt, historical=True)
    if (_integer(run.get("workflow_id"), "workflow ID"), run.get("status"), run.get("conclusion")) != (workflow_id, "completed", "failure"):
        raise ValueError("expected a terminal draft read failure from the selected benchmark workflow")
    jobs = _completed_dispatch_jobs(target, identifier, attempt)
    names = [job.get("name") for job in jobs]
    if any(not isinstance(name, str) or not name for name in names) or len(set(names)) != len(jobs) or "verify" not in names:
        raise ValueError("ambiguous benchmark job history")
    failed = [job for job in jobs if job.get("conclusion") == "failure"]
    if len(failed) != 1 or failed[0]["name"] not in {"fetch", "confirm-draft"}:
        raise ValueError("benchmark draft retrieval or confirmation must be the only failed job")
    failed_job = failed[0]["name"]
    early = failed_job == "fetch"
    failed_step = _RETRIEVE if early else _CONFIRM
    gates = {
        "runtime": (_RETAIN,),
        "fetch": (_RETRIEVE, _TRANSIENT, _UPLOAD) if early else (_RETRIEVE, _UPLOAD),
        "verify": () if early else (_VERIFY,),
        "confirm-draft": () if early else (_CONFIRM, _TRANSIENT),
    }
    job_conclusions = {"fetch": "failure", "verify": "skipped", "confirm-draft": "skipped"} if early else {"confirm-draft": "failure"}
    step_conclusions = {(failed_job, failed_step): "failure"}
    if early:
        step_conclusions["fetch", _UPLOAD] = "skipped"
    job_ids = _validate_jobs(
        tuple(gates.items()),
        (),
        run,
        jobs,
        recovery="inspect the original benchmark draft read failure",
        job_conclusions=job_conclusions,
        step_conclusions=step_conclusions,
    )
    if any(step.get("conclusion") not in ("success", "skipped") for step in failed[0]["steps"] if step.get("name") != failed_step):
        raise ValueError("benchmark draft read must be the only failed step")
    if any(job.get("conclusion") not in ("success", "skipped") for job in jobs if job["name"] != failed_job):
        raise ValueError("benchmark draft read must be the only failed job")
    receipt = _dispatch_input_artifact(target, run, inputs, kind="benchmark")
    return deterministic_json(
        {
            "reason": "exhausted GitHub read retries",
            "failed_job": failed_job,
            "run": identifier,
            "original_attempt": 1,
            "failed_attempt": attempt,
            "recovery_attempt": attempt + 1,
            "workflow": workflow_id,
            "transfer": inputs["digest"],
            "jobs": job_ids,
            "receipt": receipt,
        }
    )


def _benchmark_recovery(
    target: ReleaseTarget, workflow: str, identifier: int, inputs: dict[str, str], *, state: Path | None = None
) -> tuple[dict[str, Any], list[str]]:
    read = partial(api, repository=target.repository)
    run = _benchmark_run(target, workflow, identifier, attempt=None)
    definition = _object(read(f"actions/workflows/{workflow}"), "benchmark workflow")
    workflow_id = _workflow_identity(f".github/workflows/{workflow}", None, definition)
    if _integer(run.get("workflow_id"), "workflow ID") != workflow_id:
        raise ValueError("benchmark recovery workflow ID differs")
    history = read_pages(read, f"actions/workflows/{workflow}/runs?event=workflow_dispatch&branch={target.tag}&head_sha={target.commit}", "workflow_runs")
    if [_integer(candidate.get("id"), "benchmark run ID") for candidate in history] != [identifier]:
        raise ValueError("ambiguous original benchmark dispatch history")
    prior = []
    for attempt in range(1, run["run_attempt"]):
        proof = _failed_fetch(target, workflow, inputs, identifier, attempt, workflow_id)
        if state is not None and _read(state / f"benchmark-recovery-{attempt + 1}.json", 4096) != proof:
            raise ValueError("benchmark recovery differs from the retained authorization")
        prior.append(sha256(proof))
    return _current_dispatch(target, run, "benchmark attempt changed during recovery"), prior


def _resume_benchmark(settings: Config, target: ReleaseTarget, state: Path, workflow: str, inputs: dict[str, str], identifier: int) -> None:
    from research_repo_tools.release_assets import _observe_release_target, _require_reviewed_inventory
    from research_repo_tools.release_staging import review_digest, staged_inventory

    run, _ = _benchmark_recovery(target, workflow, identifier, inputs, state=state)
    attempt = run["run_attempt"]
    if attempt > 1 and (_active_dispatch(run) or (run.get("status"), run.get("conclusion")) == ("completed", "success")):
        print(f"Inspect benchmark recovery at https://github.com/{target.repository}/actions/runs/{identifier}/attempts/{attempt}")
        return
    if (run.get("status"), run.get("conclusion")) != ("completed", "failure"):
        raise ValueError("benchmark recovery requires a terminal failed run")
    proof = _failed_fetch(target, workflow, inputs, identifier, attempt, run["workflow_id"])
    transfer = inputs["transfer"].encode("utf-8")
    inventory = staged_inventory(target, transfer, inputs["digest"])
    draft = _observe_release_target(settings.root, target, checkout=settings.root)
    _require_reviewed_inventory(draft, inventory)
    if review_digest(draft, inputs["digest"]) != _digest_file(state / "staged-content.sha256"):
        raise ValueError("draft differs from the original staged handoff")
    current = _current_dispatch(target, run, "benchmark attempt changed before recovery")
    if (current.get("status"), current.get("conclusion")) != ("completed", "failure"):
        raise ValueError("benchmark attempt changed before recovery")
    journal = state / "benchmark-dispatch.json"
    request = _benchmark_request(journal, target, inputs)
    if _benchmark_run_id(journal.with_suffix(".run.json"), request) != identifier or _read(state / "transfer.json", 1024 * 1024) != transfer:
        raise ValueError("original benchmark handoff changed before recovery")
    next_attempt = _dispatch_attempt(attempt + 1)
    claim = state / f"benchmark-recovery-{next_attempt}.json"
    try:
        _publish_new_file(claim, proof)
    except FileExistsError:
        if _read(claim, 4096) != proof:
            raise ValueError("conflicting benchmark recovery claim") from None
        raise ValueError(f"benchmark rerun outcome is uncertain; inspect run {identifier} for attempt {next_attempt} and preserve {claim}") from None
    try:
        run_command_bytes("gh", ["api", "--include", "--method", "POST", f"repos/{target.repository}/actions/runs/{identifier}/rerun"], cwd=settings.root)
    except ExecutableNotFoundError as error:
        _remove_unsent_claim(claim, error)
        raise
    except (OSError, subprocess.SubprocessError) as error:
        # gh --include puts the HTTP status on the first stdout line. A body or
        # stderr message mentioning another status does not establish rejection.
        if isinstance(error, subprocess.CalledProcessError) and isinstance(error.stdout, bytes):
            rejected = re.match(rb"HTTP/\d+(?:\.\d+)? (400|401|403|404|405|422|429)(?:[ \r\n]|$)", error.stdout)
            if rejected:
                status = rejected[1].decode("ascii")
                try:
                    claim.unlink(missing_ok=True)
                except OSError as cleanup:
                    raise ValueError(f"GitHub rejected the benchmark rerun (HTTP {status}); could not release the claim at {claim}: {cleanup}") from error
                raise ValueError(f"GitHub rejected the benchmark rerun (HTTP {status}); correct the rejection and retry --resume-fetch {identifier}") from error
        detail = error.stderr if isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)) else None
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", "replace")
        diagnostic = workflow_diagnostic(detail or str(error), single_line=True)
        raise ValueError(f"benchmark rerun outcome is uncertain; inspect run {identifier} and preserve {claim}: {diagnostic}") from error
    print(f"Requested benchmark run {identifier} attempt {next_attempt} after the transient draft read failure in attempt {attempt}.")


def verify_benchmark(settings: Config, target: ReleaseTarget, transfer: bytes | None, *, record_review: bool) -> None:
    """Bind draft approval to the original verifier and reauthenticate it before publication."""
    from research_repo_tools.release_workflow import _state

    config = _configuration(settings, commit=target.commit)
    workflow = config.get("benchmark-workflow")
    if workflow is None:
        return
    if transfer is None:
        raise ValueError("benchmark publication requires the original reviewed transfer; use release workflow publish")
    state = _state(settings, target.tag, target.commit)
    inputs = _benchmark_inputs(target, transfer)
    journal = state / "benchmark-dispatch.json"
    if not journal.is_file():
        raise ValueError("missing benchmark dispatch request; run just release-benchmarks for the staged transfer")
    request = _benchmark_request(journal, target, inputs)
    receipt = journal.with_suffix(".run.json")
    if not receipt.is_file():
        raise ValueError("benchmark dispatch outcome is uncertain; recover the original run with just release-benchmarks TAG --recover-run RUN_ID")
    identifier = _benchmark_run_id(receipt, request)
    recovery = []
    if (state / "benchmark-recovery-2.json").exists(follow_symlinks=False):
        run, recovery = _benchmark_recovery(target, workflow, identifier, inputs, state=state)
        if not recovery or (state / f"benchmark-recovery-{run['run_attempt'] + 1}.json").exists(follow_symlinks=False):
            raise ValueError("benchmark recovery has not reached its authorized attempt")
    else:
        run = _benchmark_run(target, workflow, identifier)
    attempt = run["run_attempt"]
    read = partial(api, repository=target.repository)
    definition = _object(read(f"actions/workflows/{workflow}"), "configured benchmark workflow")
    workflow_id = _workflow_identity(f".github/workflows/{workflow}", None, definition)
    if _integer(run.get("workflow_id"), "benchmark workflow ID") != workflow_id:
        raise ValueError("benchmark run differs from the configured workflow ID")
    if (run.get("status"), run.get("conclusion")) != ("completed", "success"):
        raise ValueError(f"benchmark run {identifier} attempt {attempt} has not succeeded ({run.get('status')}, {run.get('conclusion')})")
    job = config.get("benchmark-job", "confirm-draft")
    step = config.get("benchmark-step", _CONFIRM if job == "confirm-draft" else _VERIFY)
    jobs = read_pages(read, f"actions/runs/{identifier}/attempts/{attempt}/jobs", "jobs")
    gates = {"verify": (_VERIFY,), "confirm-draft": (_CONFIRM,)}
    if recovery:
        gates.update({"runtime": (_RETAIN,), "fetch": (_RETRIEVE, _UPLOAD)})
    gates[job] = tuple(dict.fromkeys((*gates.get(job, ()), step)))
    verified = _validate_jobs(tuple(gates.items()), (), run, jobs, recovery="inspect the original benchmark verifier")
    artifact = _dispatch_input_artifact(target, run, inputs, kind="benchmark")
    current = _current_dispatch(target, run, "benchmark run identity changed during verification")
    if (current.get("status"), current.get("conclusion")) != ("completed", "success"):
        raise ValueError("benchmark run is no longer successful")
    selection = deterministic_json(
        {
            "repository": target.repository,
            "tag": target.tag,
            "commit": target.commit,
            "release_id": target.release_id,
            "workflow": workflow,
            "workflow_id": workflow_id,
            "run": identifier,
            "attempt": attempt,
            **({"recovery": recovery} if recovery else {}),
            "jobs": verified,
            "job": verified[job],
            "receipt": artifact,
            "transfer_sha256": inputs["digest"],
        }
    )
    if recovery:
        latest, confirmed = _benchmark_recovery(target, workflow, identifier, inputs, state=state)
        if confirmed != recovery or (latest.get("status"), latest.get("conclusion")) != ("completed", "success"):
            raise ValueError("benchmark recovery changed during verification")
    reviewed = state / "reviewed-benchmark.json"
    if record_review:
        _retain(reviewed, selection)
        print(f"Verified benchmark run {identifier} attempt {attempt}, job {verified[job]}, for transfer {inputs['digest']}")
    elif not reviewed.is_file() or _read(reviewed, len(selection)) != selection:
        raise ValueError("benchmark verification differs from the original draft review; check the handoff and run just release-review")


def _recover_dispatch_receipt(
    target: ReleaseTarget, run: dict[str, Any], inputs: dict[str, Any], *, kind: Literal["registry", "benchmark"] = "registry"
) -> dict[str, Any]:
    """Match the immutable dispatch receipt and return the original attempt's current state."""
    _dispatch_input_artifact(target, run, inputs, kind=kind)
    return _current_dispatch(target, run, f"{kind} dispatch identity changed during receipt recovery")


def _dispatch_input_artifact(target: ReleaseTarget, run: dict[str, Any], inputs: dict[str, Any], *, kind: Literal["registry", "benchmark"]) -> dict[str, Any]:
    identifier = run["id"]
    attempt = _dispatch_attempt(run["run_attempt"])
    if kind == "registry" and attempt != 1:
        raise ValueError(f"ambiguous {kind} dispatch; restoring a missing receipt requires the original attempt")
    _integer(run.get("workflow_id"), "dispatch workflow ID")
    repository = _object(run.get("repository"), "dispatch repository")
    head = _object(run.get("head_repository"), "dispatch head repository")
    if (
        _integer(repository.get("id"), "dispatch repository ID") != _integer(head.get("id"), "dispatch head repository ID")
        or repository.get("full_name") != target.repository
        or head.get("full_name") != target.repository
    ):
        raise ValueError(f"{kind} dispatch repository differs from the target")
    read = partial(api, repository=target.repository)
    name = f"{kind}-dispatch-{identifier}-{attempt}"
    artifacts = read_pages(read, f"actions/runs/{identifier}/artifacts", "artifacts")
    matches = [item for item in artifacts if item.get("name") == name]
    if len(matches) > 1 or (not matches and run.get("status") == "completed"):
        raise ValueError(
            f"ambiguous {kind} dispatch; run {identifier} has no unique {name} receipt; restore the original run response or reconcile before retrying"
        )
    if len(matches) != 1:
        raise ValueError(f"ambiguous {kind} dispatch; wait for the original verification job's {name} receipt and retry")
    limit = 1024 * 1024
    artifact = artifact_identity(matches[0], run, name, max_bytes=limit)
    with TemporaryDirectory() as temporary:
        output = Path(temporary).resolve() / "receipt"
        member = f"{kind}-dispatch.json"
        download_artifact(target.repository, artifact, output, (member,), max_bytes=limit)
        recorded = parse_release_json(_read(output / member, limit))
    if recorded != {"run": str(identifier), "attempt": str(attempt), "inputs": inputs}:
        raise ValueError("the workflow's dispatch inputs differ from the retained request")
    return artifact


def _current_dispatch(target: ReleaseTarget, run: dict[str, Any], mismatch: str) -> dict[str, Any]:
    current = _object(api(f"actions/runs/{run['id']}", repository=target.repository), "current dispatch")
    if (
        any(_integer(current.get(key), key) != run[key] for key in ("id", "run_attempt", "workflow_id"))
        or any(current.get(key) != run.get(key) for key in ("head_branch", "head_sha", "event", "display_title", "path"))
        or any(
            _integer(_object(current.get(repo), repo).get("id"), "dispatch repository ID") != run[repo]["id"]
            or _object(current.get(repo), repo).get("full_name") != run[repo]["full_name"]
            for repo in ("repository", "head_repository")
        )
    ):
        raise ValueError(mismatch)
    return current


def _registry_inputs(
    root: Path, policy: PublishedEventPolicy, tag: str, state: Path, transfer: bytes, selected: PublishedEventSelection | _RecoveredEvent
) -> dict[str, str]:
    proof = {**asdict(selected), "transfer": sha256(transfer)}
    if policy.benchmark_asset is not None:
        owner = acquisition_directory(root, policy.validation.repository, tag)
        proof.update(
            acceptance=sha256(_read(state / "acceptance.json", 1024 * 1024)),
            acquisition=_digest_file(owner / "acquisition.sha256"),
            publication=_digest_file(owner / "publication.sha256"),
        )
    else:
        proof["native"] = parse_release_json(_read(state / "evidence" / "selection.json", 1024 * 1024))
    return {"tag": tag, "transfer": transfer.decode(), "proof": deterministic_json(proof).decode()}


def check_upload_capacity(settings: Config, target: ReleaseTarget, state: Path, transfer: bytes) -> None:
    """Prove that the reviewed inputs can carry the future published-event identity."""
    # GitHub assigns signed int64 run and artifact IDs. The original attempt and SHA-256 have fixed widths.
    largest_id = 2**63 - 1
    event = PublishedEventSelection(largest_id, 1, largest_id, "sha256:" + "0" * 64)
    _require_dispatch_capacity(_registry_inputs(settings.root, _policy(settings, target.commit), target.tag, state, transfer, event))


def recover_event(settings: Config, target: ReleaseTarget, state: Path, *, run: int, target_dir: Path) -> None:
    """Reconstruct the original published event from provider records and the reviewed signed Cargo candidate."""
    policy = _policy(settings, target.commit)
    if _settings(settings).registry != "crates-io" or policy.benchmark_asset is None:
        raise ValueError("event recovery requires an immutable Cargo release with frozen benchmark and signed native acceptance")
    transfer = _read(state / "transfer.json", 1024 * 1024)
    verify_published_inventory(settings.root, target, transfer, transfer_sha256=_digest_file(state / "reviewed.sha256"))
    selected, _, _ = _failed_event(policy, target, run, partial(api, repository=target.repository))

    def reviewed_proof() -> str:
        accepted = _object(parse_release_json(_read(state / "acceptance.json", 1024 * 1024)), "reviewed acceptance")
        if deterministic_json(accepted.get("native")) != _read(state / "evidence" / "selection.json", 1024 * 1024):
            raise ValueError("reviewed native selection differs from the frozen benchmark acceptance")
        if sha256(transfer) != _digest_file(state / "reviewed.sha256") or _read(state / "transfer.json", 1024 * 1024) != transfer:
            raise ValueError("reviewed staging transfer changed during event recovery")
        return _registry_inputs(settings.root, policy, target.tag, state, transfer, selected)["proof"]

    proof = reviewed_proof()
    archive = _compare_crate(settings, target.tag, target_dir)
    crate_sha256, recheck = _check_candidate(settings, policy, target, transfer, _object(parse_release_json(proof), "recovery proof"), archive)
    recheck()
    path = state / "published-event.json"
    if path.exists() and _read(path, 1024) != deterministic_json(asdict(selected)):
        raise ValueError("recovery conflicts with the original published-event selection")
    if reviewed_proof() != proof or sha256(_reproduced_bytes(archive)) != crate_sha256:
        raise ValueError("reviewed evidence changed during event recovery")
    _retain(state / "recovered-event.json", proof.encode("utf-8"))
    print(f"Authenticated original published event {run}, attempt 1, for release {target.release_id}.")


def _check_candidate(
    settings: Config, policy: PublishedEventPolicy, target: ReleaseTarget, transfer: bytes, proof: dict[str, Any], archive: Path
) -> tuple[str, Callable[[], None]]:
    from research_repo_tools.release_interfaces import load_evidence_policy

    native = load_evidence_policy(settings.path(_configuration(settings, commit=target.commit).get("native-policy", "tooling/release-evidence.toml")))
    return _verify_published_candidate(settings, policy, target, transfer, proof, native, reproduced_archive=archive, reproduced_tools=_tools(settings.root))


def upload(settings: Config, target: ReleaseTarget, state: Path, *, failed_run: int | None = None) -> None:
    """Verify an existing registry release or use its reviewed transfer to dispatch the configured publisher.

    Consult provider history and the saved request in state before retrying a failed publication.
    """
    publishing = _settings(settings)
    registry = publishing.registry_destination
    transfer = _read(state / "transfer.json", 1024 * 1024)
    digest = _digest_file(state / "reviewed.sha256")
    verify_published_inventory(settings.root, target, transfer, transfer_sha256=digest)
    present = lookup_version(registry, publishing.package, target.tag[1:]).present
    if present:
        _verify(settings, target, state, attempts=1, interval=0)
        print(f"Verified the published {_name(settings)} version {target.tag[1:]}.")
        return
    policy = _policy(settings, target.commit)
    history = _history(settings, target, f"Publish {target.tag} to {_name(settings)}")
    if history:
        journal = state / (f"dispatch-after-{history[-2]['id']}.json" if len(history) > 1 else "dispatch.json")
        receipt = journal.with_suffix(".run.json")
        if not journal.is_file():
            raise ValueError("ambiguous registry dispatch; reconcile the original request and provider run ID before approval")
        request = _read(journal, 1024 * 1024)
        expected = deterministic_json({"run": history[-1]["id"], "request_sha256": sha256(request)})
        saved = _object(parse_release_json(request), "original dispatch request")
        saved_inputs = _object(saved.get("inputs"), "original dispatch inputs")
        if saved.get("ref") != target.tag or saved_inputs.get("tag") != target.tag or saved_inputs.get("transfer") != transfer.decode():
            raise ValueError("registry run differs from the retained dispatch request or provider run ID")
        if not receipt.exists():
            history[-1] = _recover_dispatch_receipt(target, history[-1], saved_inputs)
            _retain(receipt, expected)
        if _read(receipt, 1024) != expected:
            raise ValueError("registry run differs from the retained dispatch request or provider run ID")
        if failed_run is None:
            latest = history[-1]
            url = f"https://github.com/{target.repository}/actions/runs/{latest['id']}"
            if not _active_dispatch(latest):
                raise ValueError(f"inspect the completed registry run and registry before retrying: {url}")
            if latest["run_attempt"] > 1:
                _require_registry_rerun(target, history, latest["id"], latest["run_attempt"])
            proof = saved_inputs.get("proof")
            if not isinstance(proof, str):
                raise ValueError("missing published-event proof in the original dispatch request")
            selected = _event_selection(_object(parse_release_json(proof), "original published-event proof"))
            if isinstance(selected, _RecoveredEvent):
                _, recheck = _recheck_recovery(policy, target, selected, partial(api, repository=target.repository))
                recheck()
            else:
                verify_published_event(policy, target, selected, partial(api, repository=target.repository))
            print(f"Continue the existing registry deployment at {url}")
            return
    if failed_run is not None:
        _retryable(target, history, failed_run)
    recovery = state / "recovered-event.json"
    if recovery.exists():
        original = _read(recovery, 1024 * 1024)
        selected = _event_selection(_object(parse_release_json(original), "recovered event proof"))
        if not isinstance(selected, _RecoveredEvent) or policy.benchmark_asset is None or registry != "crates-io":
            raise ValueError("invalid recovered Cargo event")
        _, recheck = _recheck_recovery(policy, target, selected, partial(api, repository=target.repository))
        recheck()
        inputs = _registry_inputs(settings.root, policy, target.tag, state, transfer, selected)
        if inputs["proof"].encode("utf-8") != original:
            raise ValueError("reviewed evidence differs from the reconstructed event receipt")
    else:
        selected = _selection(policy, target)
        inputs = _registry_inputs(settings.root, policy, target.tag, state, transfer, selected)
    _retain(state / "published-event.json", deterministic_json(asdict(selected)))
    _dispatch(
        settings,
        target,
        _registry_workflow(settings, target.commit),
        inputs,
        state / (f"dispatch-after-{failed_run}.json" if failed_run is not None else "dispatch.json"),
    )


def _tools(root: Path) -> dict[str, str]:
    return {tool: run_safe_command(tool, flags, cwd=root).stdout.strip() for tool, flags in (("cargo", ["--version"]), ("rustc", ["--version", "--verbose"]))}


def _native_files(settings: Config, target: ReleaseTarget, release: GitHubRelease, native: object, archive: Path | None) -> dict[str, bytes]:
    from research_repo_tools import release_validation
    from research_repo_tools.release_evidence import verify_release_evidence
    from research_repo_tools.release_interfaces import _registry_evidence_policy, load_evidence_policy

    selected = _object(native, "reviewed native selection")
    files: dict[str, bytes] = {}
    if target.repository == release_validation.REPOSITORY:
        # This project's distributions and signed manifest have separate producer
        # artifacts and another signature from tag promotion.
        from research_repo_tools.release_backup import _distribution_selection

        with TemporaryDirectory() as directory:
            output = Path(directory) / "dist"
            document, inventory = release_validation._verify_release_assets(target.tag, target.commit, target.release_id, output=output)
            if deterministic_json(selected) != _distribution_selection(document):
                raise ValueError("original signed Python distribution selection changed")
            if inventory != frozenset(release.assets):
                raise ValueError("signed promotion inventory differs from the reviewed immutable release")
            files = {path.name: path.read_bytes() for path in output.iterdir()}
    else:
        path = settings.path(_configuration(settings, commit=target.commit).get("native-policy", "tooling/release-evidence.toml"))
        policy = _registry_evidence_policy(settings, load_evidence_policy(path))
        if policy.validation.repository != target.repository:
            raise ValueError("dispatch target differs from the native evidence repository")
        verify_release_evidence(
            policy,
            target.tag[1:],
            target.commit,
            partial(api, repository=target.repository),
            expected=deterministic_json(selected),
            collect_files=files,
            reproduced_archive=archive,
            reproduced_tools=_tools(settings.root) if archive is not None else None,
        )
    immutable = {name: (size, digest) for name, _, size, digest in release.assets}
    if not files or any(immutable.get(name) != (len(data), sha256(data)) for name, data in files.items()):
        raise ValueError("signed native bytes differ from the reviewed immutable release")
    return files


def hosted(settings: Config, args: argparse.Namespace) -> None:
    """Authenticate the runner event or dispatch before its job may advance."""
    report_deadline = args.operation == "check-dispatch" and args.print_upload_deadline
    with redirect_stdout(sys.stderr) if report_deadline else nullcontext():
        deadline = _verify_hosted(settings, args)
    if deadline is not None:
        print(deadline)


def _verify_hosted(settings: Config, args: argparse.Namespace) -> int | None:
    publishing = _settings(settings)
    if args.operation == "check-dispatch" and publishing.registry is None:
        raise ValueError("registry dispatch requires a configured registry")
    if os.environ.get("GITHUB_REPOSITORY") != publishing.repository:
        raise ValueError("unexpected workflow repository")
    event = _object(parse_release_json(_read(Path(_runner_value("GITHUB_EVENT_PATH")), 1024 * 1024)), "workflow event")
    commit = _sha(_runner_value("GITHUB_SHA"))
    ref = _runner_value("GITHUB_REF")
    event_name = _runner_value("GITHUB_EVENT_NAME")
    if args.operation == "event-receipt":
        if event_name != "release" or _runner_value("GITHUB_RUN_ATTEMPT") != "1":
            raise ValueError("expected original published release event")
        run_id = _runner_number("GITHUB_RUN_ID")
        source = validate_event(event, publishing.repository, commit, ref)
        policy = _policy(settings, commit)
        observed = check_reviewed_release(settings, source.tag, event=source, require_crate_asset=publishing.registry == "crates-io")
        if not observed.immutable:
            raise ValueError("registry dispatch requires an immutable release")
        receipt = dict(repository=publishing.repository, tag=source.tag, commit=commit, release_id=source.release_id, run=str(run_id), attempt="1")
        if policy.benchmark_asset is not None:
            digests = {name: digest for name, _, _, digest in observed.assets}
            receipt.update(
                crate_sha256=_digest(digests.get(f"{publishing.package}-{source.tag[1:]}.crate"), "published crate"),
                acceptance_sha256=_digest(digests.get(policy.acceptance_asset), "published acceptance"),
            )
        _retain(args.output, deterministic_json(receipt))
        return None
    if event_name != "workflow_dispatch":
        raise ValueError("expected a registry workflow dispatch")
    attempt = _dispatch_attempt(_runner_number("GITHUB_RUN_ATTEMPT"))
    policy = _policy(settings, commit)
    inputs = _object(event.get("inputs"), "registry dispatch inputs", {"tag", "transfer", "proof"})
    serialized, selected = inputs["transfer"], inputs["proof"]
    if not isinstance(serialized, str) or not isinstance(selected, str):
        raise ValueError("registry dispatch requires the original serialized transfer and proof")
    transfer = serialized.encode("utf-8")
    transfer_record = _object(parse_release_json(transfer), "registry dispatch transfer")
    target = parse_release_target(deterministic_json(transfer_record.get("target")))
    if (publishing.repository, ref, commit, inputs["tag"]) != (target.repository, f"refs/tags/{target.tag}", target.commit, target.tag):
        raise ValueError("registry dispatch assertions differ from the release target")
    raw = _object(parse_release_json(selected), "registry dispatch proof")
    fields = {"run", "attempt", "transfer"}
    fields.update({"recovery"} if "recovery" in raw else {"artifact", "digest"})
    fields.update(("acceptance", "acquisition", "publication") if policy.benchmark_asset is not None else ("native",))
    proof = _object(raw, "registry dispatch proof", fields)
    selection = _event_selection(proof)
    digest = _digest(proof.get("transfer"), "reviewed transfer digest")
    release = verify_published_inventory(settings.root, target, transfer, transfer_sha256=digest)
    archive = None
    if publishing.registry == "crates-io":
        if args.target_dir is None:
            raise ValueError("registry approval requires the exact Cargo packaging directory")
        archive = _compare_crate(settings, target.tag, args.target_dir)
    files: dict[str, bytes] = {}
    if policy.benchmark_asset is not None:
        if archive is None:
            raise ValueError("benchmark candidate approval requires reproduced crate bytes")
        _, recheck_event = _check_candidate(settings, policy, target, transfer, proof, archive)
    else:
        if isinstance(selection, _RecoveredEvent):
            raise ValueError("event recovery requires the frozen Cargo candidate acceptance")
        _, recheck_event = _receive_event(
            policy,
            target,
            selection,
            partial(api, repository=target.repository),
        )
        check_reviewed_release(settings, target.tag, target=target, require_crate_asset=publishing.registry == "crates-io")
        files = _native_files(settings, target, release, proof.get("native"), archive)
    if args.output is not None and publishing.registry != "pypi":
        raise ValueError("distribution output requires a Python release")
    if args.github_output is not None:
        if args.output is None or args.github_output.resolve().is_relative_to(args.output.resolve()) or not args.github_output.is_file():
            raise ValueError("the Actions command file must exist outside the verified Python distributions")
        if max(selection.run, target.release_id) >= 10**19:
            raise ValueError("published release or run ID exceeds the Actions output limit")
    deadline = None
    if args.print_upload_deadline:
        from research_repo_tools.release_evidence import _verified_upload_deadline

        if args.output is None or publishing.registry != "pypi":
            raise ValueError("the upload deadline requires verified Python distribution output")
        deadline = _verified_upload_deadline(_object(proof.get("native"), "reviewed native selection"))
    if attempt > 1:
        # Actions preserves the original event inputs on a rerun of the same run ID.
        history = _history(settings, target, f"Publish {target.tag} to {_name(settings)}")
        _require_registry_rerun(target, history, _runner_number("GITHUB_RUN_ID"), attempt)
    if lookup_version(publishing.registry_destination, publishing.package, target.tag[1:]).present:
        raise ValueError("registry version already exists; verify its checksum before recovery")
    output = nullcontext()
    if args.output is not None:
        verified = {name: (len(data), sha256(data)) for name, data in files.items()}
        output = publish_directory(args.output, verify_existing=partial(_check_existing_assets, verified))
    with output as stage:
        if stage is not None:
            if not any(name.endswith(".whl") for name in files) or not any(name.endswith(".tar.gz") for name in files):
                raise ValueError("expected the signed Python wheel and source distribution")
            for name, data in files.items():
                (stage / name).write_bytes(data)
        verify_published_inventory(settings.root, target, transfer, transfer_sha256=digest)
        recheck_event()
    if archive is not None:
        print("Verified an independently packaged Cargo archive from the exact checkout against the reviewed release.")
    if args.github_output is not None:
        from packaging.utils import canonicalize_name

        from research_repo_tools.ci import export_environment

        values = {
            "published_run_id": str(selection.run),
            "published_run_attempt": str(selection.attempt),
            "published_release_id": str(target.release_id),
            "pypi_project": canonicalize_name(publishing.package),
        }
        export_environment(args.github_output, tuple(values), environment=values)
    return deadline
