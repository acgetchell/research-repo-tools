"""Promote immutable distributions from one trusted, complete main-push attempt.

This module deliberately uses only the standard library: release runners load
this reviewed source directly, without installing the distribution under review.
GitHub CLI authenticates transport and verifies Sigstore signatures. Parsed JSON
alone never establishes trust. Consumers supply their own validation policy;
registry upload, Rust packaging and scientific gates remain their responsibility.
"""

import gzip
import hashlib
import io
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import zipfile
from collections.abc import Callable, Iterator, Mapping, MutableMapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING or __package__ not in (None, ""):
    from research_repo_tools._archive_paths import ArchivePaths, archive_errors
    from research_repo_tools._console import console_text, write_stdout
    from research_repo_tools._diagnostics import CommandParser, format_exception_diagnostics
    from research_repo_tools._diagnostics import redact_credentials as redact_release_diagnostic
    from research_repo_tools._git_checkout import READ_ONLY_OPTIONS, git_context, require_checkout
    from research_repo_tools._parsed_values import positive_integer as _integer
    from research_repo_tools.files import _publish, _publish_new_file, replace_many
    from research_repo_tools.release_summary import render_distribution_summary
else:
    # The install-free runner loads reviewed sibling source, never site packages.
    import runpy

    _archive_helpers = runpy.run_path(str(Path(__file__).with_name("_archive_paths.py")))
    ArchivePaths, archive_errors = _archive_helpers["ArchivePaths"], _archive_helpers["archive_errors"]
    _console_helpers = runpy.run_path(str(Path(__file__).with_name("_console.py")))
    console_text, write_stdout = _console_helpers["console_text"], _console_helpers["write_stdout"]
    _diagnostic_helpers = runpy.run_path(str(Path(__file__).with_name("_diagnostics.py")))
    CommandParser = _diagnostic_helpers["CommandParser"]
    format_exception_diagnostics = _diagnostic_helpers["format_exception_diagnostics"]
    redact_release_diagnostic = _diagnostic_helpers["redact_credentials"]
    _checkout_helpers = runpy.run_path(str(Path(__file__).with_name("_git_checkout.py")))
    READ_ONLY_OPTIONS, require_checkout = _checkout_helpers["READ_ONLY_OPTIONS"], _checkout_helpers["require_checkout"]
    git_context = _checkout_helpers["git_context"]
    _integer = runpy.run_path(str(Path(__file__).with_name("_parsed_values.py")))["positive_integer"]
    _file_helpers = runpy.run_path(str(Path(__file__).with_name("files.py")))
    replace_many, _publish_new_file = _file_helpers["replace_many"], _file_helpers["_publish_new_file"]
    _publish = _file_helpers["_publish"]
    render_distribution_summary = runpy.run_path(str(Path(__file__).with_name("release_summary.py")))["render_distribution_summary"]

__all__ = [
    "ArtifactBackup",
    "RunAttemptPolicy",
    "ValidationPolicy",
    "api",
    "artifact_identity",
    "distribution_names",
    "download_artifact",
    "parse_release_json",
    "read_pages",
    "read_run_attempt",
    "redact_release_diagnostic",
    "select_main_run",
    "validate_jobs",
    "validate_run",
    "verify_attestation",
    "verify_distributions",
    "verify_run_attempt",
]

REPOSITORY = "acgetchell/research-repo-tools"
BUNDLE = "release-attestation.json"
MANIFEST = "validation.json"
VALIDATION_BUNDLE = "validation.sigstore.json"
SCHEMA = "research-repo-tools/validated-distributions/v1"
PROMOTION = "https://github.com/acgetchell/research-repo-tools/attestations/release-promotion/v1"
MAX_BYTES = 32 * 1024 * 1024
_IN_MEMORY_ARCHIVE_ERRORS = (*archive_errors(), NotImplementedError, OSError)
_DEFAULT_WAIT_ATTEMPTS = 241
_DEFAULT_WAIT_INTERVAL = 30
_MAX_WAIT_ATTEMPTS = 721
_GH_EXECUTABLE = ContextVar("release_gh_executable", default="gh")
_GH_READ_DEADLINE = ContextVar[float | None]("release_gh_read_deadline", default=None)
_RECOVERY = (
    "Rerun ALL jobs of the original main-push {workflow} run for this exact commit within GitHub's 30-day rerun window, then retry preparation. "
    "After that window, land a new reviewed commit on main and follow the explicitly authorized unpublished-candidate correction procedure; preserve published releases. "
    "Do not dispatch, rebuild locally, or substitute PR artifacts or another commit silently."
)


def _object(value: Any, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{context} must be a JSON object")
    return value


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def parse_release_json(payload: str | bytes) -> Any:
    """Parse bounded UTF-8 evidence, rejecting duplicate/nonfinite/deep JSON."""

    def finite(value: str) -> float:
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("nonfinite JSON number")
        return number

    try:
        if len(payload) > MAX_BYTES:
            raise ValueError("release JSON exceeds the byte bound")
        source = payload.decode("utf-8") if isinstance(payload, bytes) else payload
        if len(source.encode("utf-8")) > MAX_BYTES:
            raise ValueError("release JSON exceeds the byte bound")
        value = json.loads(source, object_pairs_hook=_pairs, parse_constant=finite, parse_float=finite)
        pending = [(value, 0)]
        while pending:
            item, depth = pending.pop()
            if depth > 128:
                raise ValueError("release JSON exceeds 128 levels of nesting")
            if isinstance(item, str):
                item.encode("utf-8")
            elif isinstance(item, dict):
                pending.extend((key, depth + 1) for key in item)
                pending.extend((child, depth + 1) for child in item.values())
            elif isinstance(item, list):
                pending.extend((child, depth + 1) for child in item)
        return value
    except (UnicodeError, RecursionError) as error:
        raise ValueError("release JSON must be bounded, shallow UTF-8") from error


_json = parse_release_json


def _bytes(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _same_json(observed: object, expected: object) -> bool:
    """Compare parsed evidence independent of key order, preserving booleans and numeric types."""
    if type(observed) is not type(expected):
        return False
    if isinstance(observed, dict) and isinstance(expected, dict):
        return observed.keys() == expected.keys() and all(_same_json(value, expected[key]) for key, value in observed.items())
    if isinstance(observed, list) and isinstance(expected, list):
        return len(observed) == len(expected) and all(_same_json(left, right) for left, right in zip(observed, expected, strict=True))
    if isinstance(observed, float) and isinstance(expected, float):
        return observed.hex() == expected.hex()  # Preserve signed zero in recorded evidence.
    return observed == expected


def _sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _commit(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise ValueError("expected a full lowercase commit SHA")
    return value


def _repository(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value) is None or any(part in {".", ".."} for part in value.split("/")):
        raise ValueError("repository must be owner/name")
    return value


def _python_package(package: str) -> str:
    if not isinstance(package, str) or re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", package) is None:
        raise ValueError("expected a Python distribution package name")
    return re.sub(r"[-_.]+", "_", package).lower()


def _stable_tag(value: object) -> str:
    """Parse the exact stable tag used to identify distribution artifacts."""
    if not isinstance(value, str) or re.fullmatch(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", value) is None:
        raise ValueError("release assets require a canonical stable vX.Y.Z tag")
    return value


def distribution_names(tag: str, *, package: str = "research-repo-tools", filenames: tuple[str, ...] | None = None) -> tuple[str, ...]:
    """Validate a stable version's explicit wheel/sdist inventory, without a tag lookup.

    Omitted filenames select one universal wheel and sdist. Native wheels and
    multiple wheel tags require an explicit inventory; no globbing is performed.
    """
    prefix = f"{_python_package(package)}-{_stable_tag(tag)[1:]}"
    names = tuple(filenames) if filenames is not None else (f"{prefix}-py3-none-any.whl", f"{prefix}.tar.gz")
    wheel = re.escape(prefix) + r"-(?:[0-9][A-Za-z0-9_]*-)?[A-Za-z0-9_.]+-[A-Za-z0-9_.]+-[A-Za-z0-9_.]+\.whl"
    if (
        not 2 <= len(names) <= 64
        or any(not isinstance(name, str) for name in names)  # ty: ignore[redundant-condition-strict]  Validate untyped distribution manifests.
        or len({name.casefold() for name in names}) != len(names)
        or names.count(f"{prefix}.tar.gz") != 1
        or any(name != f"{prefix}.tar.gz" and re.fullmatch(wheel, name) is None for name in names)
    ):
        raise ValueError("distribution inventory requires one matching sdist and distinct matching wheel filenames")
    return tuple(sorted(names))


def _policy_name(value: object, context: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"{context} requires nonempty single-line names")
    value.encode("utf-8")
    return value


def _requirements(value: object, context: str, *, unique_values: bool = True) -> tuple[tuple[str, tuple[str, ...]], ...]:
    if not isinstance(value, (tuple, list)):
        raise ValueError(f"{context} requires a sequence of job/requirement pairs")
    result = []
    for pair in value:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise ValueError(f"{context} requires job/requirement pairs")
        name = _policy_name(pair[0], context)
        values = pair[1]
        if not isinstance(values, (tuple, list)) or not values:
            raise ValueError(f"{context} requires a nonempty sequence for each job")
        requirements = tuple(_policy_name(item, context) for item in values)
        if unique_values and len(set(requirements)) != len(requirements):
            raise ValueError(f"{context} requires distinct names for each job")
        result.append((name, requirements))
    if len(dict(result)) != len(result):
        raise ValueError(f"{context} requires unique job names")
    return tuple(result)


def _workflow_policy(
    repository: str,
    workflow: str,
    workflow_name: str,
    required_steps: object,
    runner_labels: object,
) -> tuple[tuple[tuple[str, tuple[str, ...]], ...], tuple[tuple[str, tuple[str, ...]], ...]]:
    _repository(repository)
    steps = _requirements(required_steps, "step requirements")
    labels = _requirements(runner_labels, "runner labels", unique_values=False)
    if not isinstance(workflow, str) or re.fullmatch(r"\.github/workflows/[A-Za-z0-9_-]+\.yml", workflow) is None:
        raise ValueError("workflow must be an explicit .github/workflows/*.yml path")
    _policy_name(workflow_name, "workflow name")
    names = {name for name, _ in steps}
    if not names:
        raise ValueError("validation policy requires unique named jobs and nonempty step requirements")
    if any(name not in names for name, _ in labels):
        raise ValueError("runner labels require unique required-job names and nonempty labels")
    return steps, labels


@dataclass(frozen=True)
class ValidationPolicy:
    """Trusted repository/workflow and named gates, independent of registry policy."""

    repository: str
    workflow: str
    workflow_name: str
    required_steps: tuple[tuple[str, tuple[str, ...]], ...]
    branch: str = "main"
    runner_labels: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def __post_init__(self) -> None:
        steps, labels = _workflow_policy(self.repository, self.workflow, self.workflow_name, self.required_steps, self.runner_labels)
        object.__setattr__(self, "required_steps", steps)
        object.__setattr__(self, "runner_labels", labels)
        if not isinstance(self.branch, str) or re.fullmatch(r"[A-Za-z0-9_/-]+", self.branch) is None or any(not part for part in self.branch.split("/")):
            raise ValueError("branch must be an explicit portable branch name")


@dataclass(frozen=True, slots=True)
class RunAttemptPolicy:
    """Pin the provider and numeric repository/workflow identities for branch-based Actions jobs."""

    validation: ValidationPolicy
    repository_id: int
    workflow_id: int
    app_id: int
    event: str = "push"

    def __post_init__(self) -> None:
        if not isinstance(self.validation, ValidationPolicy):
            raise TypeError("validation must be a ValidationPolicy")
        _integer(self.repository_id, "repository ID")
        _integer(self.workflow_id, "workflow ID")
        _integer(self.app_id, "GitHub App ID")
        if not isinstance(self.event, str) or re.fullmatch(r"[a-z][a-z0-9_]*", self.event) is None:
            raise ValueError("expected an explicit Actions event name")


POLICY = ValidationPolicy(
    REPOSITORY,
    ".github/workflows/ci.yml",
    "Package checks",
    (
        ("build", ("Build release distributions once", "Upload immutable distributions")),
        *(
            (
                f"{stage} ({platform})",
                steps,
            )
            for platform in ("ubuntu-24.04", "macos-15", "windows-2025")
            for stage, steps in (
                ("source", ("Retrieve distributions by immutable ID", "Verify native dependency provenance", "Validate source policy", "Run source tests")),
                ("distributions", ("Retrieve distributions by immutable ID", "Validate installed distributions")),
                ("setup", ("Retrieve distributions by immutable ID", "Exercise native setup and Cargo updates from the built wheel")),
                ("check", ("Require all native validation stages",)),
            )
        ),
        (
            "changelog-integration",
            ("Retrieve distributions by immutable ID", "Validate, install the pinned generator, and exercise source and installed contracts"),
        ),
    ),
)


def _transient_read(error: subprocess.TimeoutExpired | subprocess.CalledProcessError) -> bool:
    if isinstance(error, subprocess.TimeoutExpired):
        return True
    diagnostic = error.stderr or ""
    if isinstance(diagnostic, bytes):
        diagnostic = diagnostic.decode("utf-8", "replace")
    status = re.search(r"\bHTTP (\d{3})\b", diagnostic)
    if status:
        return status[1] in {"408", "429", "500", "502", "503", "504"}
    return any(message in diagnostic.lower() for message in ("tls handshake timeout", "connection reset by peer", "i/o timeout"))


def _remaining_seconds(deadline: float | None) -> float:
    if deadline is None:
        return math.inf
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise ValueError("deadline expired while verifying the workflow attempt")
    return seconds


def _github_timeout(limit: float) -> float:
    """Cap each transport attempt by the remaining time across all reads."""
    return min(limit, _remaining_seconds(_GH_READ_DEADLINE.get()))


def retry_github_read[T](description: str, read: Callable[[], T]) -> T:
    """Retry only an explicitly read-only transport call, before parsing its evidence."""
    for attempt in range(3):
        try:
            return read()
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            if not _transient_read(error):
                raise
            if attempt == 2:
                error.add_note(f"GitHub read {description} failed after 3 attempts. Resume the same step from the original checkout and handoff.")
                raise
            time.sleep(_github_timeout(2**attempt))
    raise AssertionError("unreachable GitHub retry state")


def gh(*args: str, cwd: Path | None = None) -> str:
    """Run the selected GitHub CLI executable and capture UTF-8 stdout within two minutes."""
    executable = _GH_EXECUTABLE.get()
    if cwd is not None:
        # Relative PATH entries belong to the caller, even when gh reads assets from a private snapshot.
        selected = shutil.which(executable)
        if selected is None:
            raise FileNotFoundError(f"GitHub CLI executable not found: {executable}")
        executable = str(Path(selected).absolute())

    def invoke() -> str:
        timeout = _github_timeout(120)
        return subprocess.run([executable, *args], cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8", timeout=timeout).stdout

    if args[:2] in (("repo", "view"), ("attestation", "verify")) or (
        args[:1] == ("api",) and all(arg in ("--paginate", "--slurp") or not arg.startswith("-") for arg in args)
    ):
        return retry_github_read(" ".join(args[:2]) if args[0] != "api" else args[-1], invoke)
    return invoke()


def api(endpoint: str, *, repository: str = REPOSITORY, deadline: float | None = None) -> Any:
    """Fetch and decode a GitHub REST response relative to the selected repository."""
    path = f"repos/{_repository(repository)}"
    if endpoint:
        path = f"{path}/{endpoint}"
    outer = _GH_READ_DEADLINE.get()
    if outer is not None:
        deadline = outer if deadline is None else min(outer, deadline)
    with _GH_READ_DEADLINE.set(deadline):
        return _json(gh("api", path))


def read_pages(read: Callable[[str], Any], endpoint: str, field: str) -> list[dict[str, Any]]:
    """Read at most 100 pages through repository-scoped authenticated transport.

    Reject changing/incomplete total counts when supplied by the provider.
    Consumers still validate collection-specific identities and duplicates.
    """
    result = []
    totals = set()
    separator = "&" if "?" in endpoint else "?"
    for page in range(1, 101):
        data = _object(read(f"{endpoint}{separator}per_page=100&page={page}"), endpoint)
        entries = data.get(field)
        if not isinstance(entries, list) or len(entries) > 100 or any(not isinstance(entry, dict) for entry in entries):
            raise ValueError(f"invalid {field} listing")
        if "total_count" in data:
            count = data["total_count"]
            if type(count) is not int or count < 0:
                raise ValueError(f"invalid {field} total count")
            totals.add(count)
        result.extend(entries)
        # At the read limit a full page needs an explicit total to prove completeness.
        if len(entries) < 100 or (page == 100 and "total_count" in data):
            if totals and totals != {len(result)}:
                raise ValueError(f"incomplete or changing {field} pagination")
            return result
    raise ValueError(f"{field} listing exceeds the bounded page limit; inspect repository evidence")


_pages = read_pages


def _workflow_id(policy: ValidationPolicy, workflow: Mapping[str, Any]) -> int:
    return _workflow_identity(policy.workflow, policy.workflow_name, workflow)


def _workflow_identity(path: str, name: str | None, workflow: Mapping[str, Any]) -> int:
    identifier = _integer(workflow.get("id"), "workflow ID")
    if workflow.get("path") != path or (name is not None and workflow.get("name") != name) or workflow.get("state") != "active":
        raise ValueError("expected active workflow identity matching the validation policy")
    return identifier


def _canonical_main_run(policy: ValidationPolicy, run: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize only the two ref-qualified spellings of this policy's branch."""
    if run.get("path") in (f"{policy.workflow}@{policy.branch}", f"{policy.workflow}@refs/heads/{policy.branch}"):
        return {**run, "path": policy.workflow}
    return dict(run)


def validate_run(policy: ValidationPolicy, run: Mapping[str, Any], commit: str, workflow: Mapping[str, Any], *, completed: bool = True) -> None:
    """Reject PRs, forks, dispatches and workflow/ref/commit/attempt mismatches."""
    _validate_branch_run(policy, run, commit, workflow, event="push", completed=completed)


def _run_recovery(policy: ValidationPolicy, event: object) -> str:
    if event == "push":
        return _RECOVERY.format(workflow=policy.workflow_name)
    return f"Rerun ALL jobs of the original {policy.workflow_name} run for this exact commit, then retry verification."


def _validate_branch_run(policy: ValidationPolicy, run: Mapping[str, Any], commit: str, workflow: Mapping[str, Any], *, event: str, completed: bool) -> None:
    _commit(commit)
    repository, head = _object(run.get("repository"), "run.repository"), _object(run.get("head_repository"), "run.head_repository")
    repo_id = _integer(repository.get("id"), "repository ID")
    if (
        repository.get("full_name") != policy.repository
        or head.get("full_name") != policy.repository
        or _integer(head.get("id"), "head repository ID") != repo_id
    ):
        raise ValueError("validation run repository or head repository differs")
    _integer(run.get("id"), "run ID")
    _integer(run.get("run_attempt"), "run attempt")
    workflow_id = _workflow_id(policy, workflow)
    if (
        _integer(run.get("workflow_id"), "run workflow ID") != workflow_id
        or _canonical_main_run(policy, run).get("path") != policy.workflow
        or run.get("event") != event
        or run.get("head_branch") != policy.branch
        or run.get("head_sha") != commit
        or (event == "push" and run.get("pull_requests", []) != [])
    ):
        kind = "main-push" if event == "push" else event
        raise ValueError(f"expected the exact commit's trusted {kind} {policy.workflow_name} run")
    if completed and (run.get("status") != "completed" or run.get("conclusion") != "success"):
        raise ValueError(f"validation run {run['id']} attempt {run['run_attempt']} is not successful; {_run_recovery(policy, event)}")


def select_main_run(
    policy: ValidationPolicy,
    commit: str,
    read: Callable[[str], Any],
    *,
    attempts: int = _DEFAULT_WAIT_ATTEMPTS,
    interval: int = _DEFAULT_WAIT_INTERVAL,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Poll one unambiguous exact run, with at most two hours of default retry delay.

    read is repository-scoped authenticated JSON transport. Only pending matching
    main-push runs are waited on. The caller's read/sleep callbacks own their
    deadlines; time spent in transport is additional to retry delay.
    Missing/failed evidence never causes a fallback.
    """
    _commit(commit)
    if type(attempts) is not int or not 1 <= attempts <= _MAX_WAIT_ATTEMPTS or type(interval) is not int or not 0 <= interval <= 30:
        raise ValueError(f"wait requires 1..{_MAX_WAIT_ATTEMPTS} attempts and an interval of 0..30 seconds")
    workflow = _object(read(f"actions/workflows/{Path(policy.workflow).name}"), "workflow")
    workflow_id = _workflow_id(policy, workflow)
    pending: list[dict[str, Any]] = []
    for index in range(attempts):
        runs = read_pages(read, f"actions/workflows/{workflow_id}/runs?event=push&branch={quote(policy.branch, safe='')}&head_sha={commit}", "workflow_runs")
        for run in runs:
            validate_run(policy, run, commit, workflow, completed=False)
            if run.get("status") not in ("queued", "in_progress", "waiting", "requested", "pending", "completed"):
                raise ValueError(f"invalid validation run status for run {run['id']} attempt {run['run_attempt']}")
        pending = [run for run in runs if run.get("status") != "completed"]
        successful = [run for run in runs if run.get("status") == "completed" and run.get("conclusion") == "success"]
        if len(successful) > 1:
            raise ValueError(f"ambiguous successful main-push validation runs for {commit}; inspect duplicate runs before retrying")
        if not pending:
            if len(successful) != 1:
                raise ValueError(f"missing or failed main-push validation for {commit}; {_RECOVERY.format(workflow=policy.workflow_name)}")
            return successful[0]
        if index + 1 < attempts:
            print(f"Waiting for exact main validation of {commit} ({index + 1}/{attempts}).", file=sys.stderr)
            sleep(interval)
    pending_urls = ", ".join(f"https://github.com/{policy.repository}/actions/runs/{run['id']} (attempt {run['run_attempt']})" for run in pending)
    raise ValueError(
        f"exact main validation is still pending after the bounded wait: {pending_urls}; "
        "wait for the original run to succeed, then retry preparation. Preserve its run/attempt and artifacts; pending validation does not require a rerun."
    )


def validate_jobs(policy: ValidationPolicy, run: Mapping[str, Any], jobs: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Require every producer/validator in this attempt, including installed checks.

    A failed-jobs-only or individual-job rerun omits the original producer and is
    rejected. A full rerun produces a new artifact and evidence for the new attempt.
    """
    return _validate_jobs(policy.required_steps, policy.runner_labels, run, jobs, recovery=_run_recovery(policy, run.get("event", "push")))


def _validate_jobs(
    required_steps: tuple[tuple[str, tuple[str, ...]], ...],
    runner_labels: tuple[tuple[str, tuple[str, ...]], ...],
    run: Mapping[str, Any],
    jobs: Sequence[Mapping[str, Any]],
    *,
    recovery: str,
    job_conclusions: Mapping[str, str] | None = None,
    step_conclusions: Mapping[tuple[str, str], str] | None = None,
) -> dict[str, int]:
    """Check each required job, runner, and step against the selected workflow attempt and return the verified job IDs."""
    if any(not isinstance(job.get("name"), str) or not job["name"] for job in jobs):
        raise ValueError("expected a nonempty job name in workflow attempt")
    result = {}
    for name, steps in required_steps:
        matches = [job for job in jobs if job.get("name") == name]
        if len(matches) != 1:
            raise ValueError(f"missing or ambiguous {name} in attempt {run['run_attempt']}; {recovery}")
        job = matches[0]
        if any(job.get(key) != run[key] for key in ("head_sha", "head_branch")) or (
            _integer(job.get("run_id"), "job run ID"),
            _integer(job.get("run_attempt"), "job attempt"),
        ) != (run["id"], run["run_attempt"]):
            raise ValueError(f"{name} belongs to another run, attempt, ref or commit")
        expected_job = (job_conclusions or {}).get(name, "success")
        if job.get("status") != "completed" or job.get("conclusion") != expected_job:
            raise ValueError(f"{name}: expected completed/{expected_job}; {recovery}")
        labels = dict(runner_labels).get(name)
        if labels is not None and (
            not isinstance(job.get("labels"), list)
            or any(not isinstance(label, str) or not label for label in job["labels"])
            or not set(labels).issubset(job["labels"])
            or "self-hosted" in job["labels"]
        ):
            raise ValueError(f"{name} did not run on the required hosted platform")
        if not isinstance(job.get("steps"), list) or any(not isinstance(step, dict) for step in job["steps"]):
            raise ValueError(f"{name} has malformed step evidence")
        for required in steps:
            found = [step for step in job.get("steps", []) if step.get("name") == required]
            expected_step = (step_conclusions or {}).get((name, required), "success")
            if len(found) != 1 or found[0].get("status") != "completed" or found[0].get("conclusion") != expected_step:
                raise ValueError(f"{name} did not validate required step {required}: expected completed/{expected_step}; {recovery}")
        result[name] = _integer(job.get("id"), "job ID")
    if len(set(result.values())) != len(result):
        raise ValueError("validation job IDs are not unique")
    return result


def _provider_check(repository: str, app_id: int, run: dict[str, Any], name: str, url: object, check: dict[str, Any]) -> int:
    identifier = _integer(check.get("id"), "check ID")
    if (
        url != f"https://api.github.com/repos/{repository}/check-runs/{identifier}"
        or check.get("name") != name
        or _integer(_object(check.get("app"), "check app").get("id"), "app ID") != app_id
        or check.get("head_sha") != run["head_sha"]
        or _integer(_object(check.get("check_suite"), "check suite").get("id"), "suite ID") != _integer(run.get("check_suite_id"), "run check suite")
        or (check.get("status"), check.get("conclusion")) != ("completed", "success")
    ):
        raise ValueError(f"check {name} has a different provider, run, job or conclusion")
    return identifier


def read_run_attempt(policy: RunAttemptPolicy, commit: str, run_id: int, attempt: int, read: Callable[[str], Any], *, completed: bool = True) -> dict[str, Any]:
    """Read the exact current run for artifact validation or a final identity check."""
    _integer(run_id, "run ID")
    _integer(attempt, "run attempt")
    validation = policy.validation
    workflow = _object(read(f"actions/workflows/{PurePosixPath(validation.workflow).name}"), "workflow")
    run = _object(read(f"actions/runs/{run_id}"), "current workflow run")
    _validate_branch_run(validation, run, commit, workflow, event=policy.event, completed=completed)
    if not completed and (run.get("status"), run.get("conclusion")) not in (("in_progress", None), ("completed", "success")):
        raise ValueError("producer must be running or successfully completed")
    if (workflow["id"], run["repository"]["id"]) != (policy.workflow_id, policy.repository_id):
        raise ValueError("run differs from the configured repository or workflow ID")
    if (run["id"], run["run_attempt"]) != (run_id, attempt):
        raise ValueError("current run or attempt differs from the selection")
    _integer(run.get("check_suite_id"), "run check suite")
    return run


def _successful_attempt(policy: RunAttemptPolicy, commit: str, workflow: dict[str, Any], read: Callable[[str], Any]) -> tuple[int, int] | None:
    """Return the sole successful attempt once all matching runs are terminal."""
    validation = policy.validation
    endpoint = f"actions/workflows/{policy.workflow_id}/runs?event={policy.event}&branch={quote(validation.branch, safe='')}&head_sha={commit}"
    candidates = read_pages(read, endpoint, "workflow_runs")
    for candidate in candidates:
        _validate_branch_run(validation, candidate, commit, workflow, event=policy.event, completed=False)
        if candidate["repository"]["id"] != policy.repository_id:
            raise ValueError("run differs from the configured repository ID")
        if candidate.get("status") not in ("queued", "in_progress", "waiting", "requested", "pending", "completed"):
            raise ValueError("invalid validation run status")
    successes = [item for item in candidates if (item["status"], item.get("conclusion")) == ("completed", "success")]
    if len(successes) > 1:
        raise ValueError("ambiguous successful workflow runs")
    if not candidates or any(item["status"] != "completed" for item in candidates):
        return None
    if not successes:
        raise ValueError("no successful workflow run")
    return _integer(successes[0]["id"], "run ID"), _integer(successes[0]["run_attempt"], "run attempt")


def verify_run_attempt(
    policy: RunAttemptPolicy,
    commit: str,
    read: Callable[[str], Any],
    *,
    run_attempt: tuple[int, int] | None = None,
    expected: Mapping[str, Any] | None = None,
    completed: bool = True,
    deadline: float | None = None,
    interval: float = 15,
) -> dict[str, Any]:
    """Select or reobserve one current attempt and its required provider-backed jobs.

    Pass expected to compare every retained identity after consuming artifacts. The result
    uses the workflow/run/attempt/check_suite/jobs/provider fields of the original
    security selection. An absolute time.monotonic deadline can span several calls.
    The GitHub API transport shares this deadline. Custom transports must bound their own blocking calls.
    With no deadline, never wait for pending runs.
    completed=False supports inspecting completed jobs inside a still-running producer.
    """
    _commit(commit)
    outer_deadline = _GH_READ_DEADLINE.get()
    if deadline is None:
        deadline = outer_deadline
    if deadline is not None:
        if not math.isfinite(deadline) or not math.isfinite(interval) or interval <= 0:
            raise ValueError("expected a finite monotonic deadline and positive polling interval")
        if outer_deadline is not None:
            deadline = min(deadline, outer_deadline)

    def observe(endpoint: str) -> Any:
        with _GH_READ_DEADLINE.set(deadline):
            _remaining_seconds(deadline)
            try:
                value = read(endpoint)
            except Exception:
                _remaining_seconds(deadline)
                raise
            _remaining_seconds(deadline)
            return value

    validation = policy.validation
    if expected is not None:
        if run_attempt is not None:
            raise ValueError("select an exact run attempt or recheck a retained selection")
        run_attempt = (_integer(expected.get("run"), "retained run ID"), _integer(expected.get("attempt"), "retained attempt"))
    discovery_workflow = None
    if run_attempt is None:
        if not completed:
            raise ValueError("an in-progress producer requires an explicit run and attempt")
        discovery_workflow = _object(observe(f"actions/workflows/{PurePosixPath(validation.workflow).name}"), "workflow")
        if _workflow_id(validation, discovery_workflow) != policy.workflow_id:
            raise ValueError("workflow differs from the configured workflow ID")
        while (run_attempt := _successful_attempt(policy, commit, discovery_workflow, observe)) is None:
            if deadline is None:
                raise ValueError("no completed unambiguous workflow run")
            time.sleep(min(interval, _remaining_seconds(deadline)))
    identifier, attempt = run_attempt
    run = read_run_attempt(policy, commit, identifier, attempt, observe, completed=completed)
    suite = run["check_suite_id"]
    jobs = read_pages(observe, f"actions/runs/{identifier}/attempts/{attempt}/jobs", "jobs")
    selected = validate_jobs(validation, run, jobs)
    prefix = f"https://api.github.com/repos/{validation.repository}/check-runs/"
    for job in jobs:
        name = job.get("name")
        if name not in selected:
            continue
        url = job.get("check_run_url")
        match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]*)", url) if isinstance(url, str) else None
        if match is None:
            raise ValueError(f"{name} has an untrusted check-run URL")
        check = _object(observe(f"check-runs/{match[1]}"), "provider check")
        _provider_check(validation.repository, policy.app_id, run, name, url, check)
    if discovery_workflow is not None and _successful_attempt(policy, commit, discovery_workflow, observe) != run_attempt:
        raise ValueError("automatic workflow selection changed during verification")
    if read_run_attempt(policy, commit, identifier, attempt, observe, completed=completed)["check_suite_id"] != suite:
        raise ValueError("check suite changed during workflow verification")
    result = {"workflow": policy.workflow_id, "run": identifier, "attempt": attempt, "check_suite": suite, "jobs": selected, "provider": policy.app_id}
    if expected is not None and not _same_json(result, dict(expected)):
        raise ValueError("provider-backed jobs or run identity differ from the retained selection")
    return result


def artifact_identity(data: object, run: Mapping[str, Any], name: str, *, max_bytes: int = MAX_BYTES, workflow: str = "Package checks") -> dict[str, Any]:
    """Bind an immutable artifact ID/digest to its exact repository/run/ref/SHA.

    GitHub does not report an artifact's attempt. Callers must use an
    attempt-specific name and verify the attempt inside its retained manifest.
    max_bytes bounds the original ZIP; pass the same bound to download_artifact.
    """
    return _artifact_identity(data, run, name, max_bytes=max_bytes, recovery=_RECOVERY.format(workflow=workflow))


def _artifact_identity(data: object, run: Mapping[str, Any], name: str, *, max_bytes: int, recovery: str) -> dict[str, Any]:
    _integer(max_bytes, "artifact byte limit")
    data = _object(data, "artifact")
    identity = _object(data.get("workflow_run"), "artifact.workflow_run")
    if data.get("name") != name or data.get("expired") is not False:
        raise ValueError(f"missing, expired or mismatched {name}; {recovery}")
    expected = {
        "id": run["id"],
        "head_sha": run["head_sha"],
        "head_branch": run["head_branch"],
        "repository_id": run["repository"]["id"],
        "head_repository_id": run["head_repository"]["id"],
    }
    for key in ("id", "repository_id", "head_repository_id"):
        _integer(identity.get(key), f"artifact {key}")
    if any(identity.get(key) != value for key, value in expected.items()):
        raise ValueError("artifact is associated with another repository, ref, run or commit")
    identifier = _integer(data.get("id"), "artifact ID")
    digest = data.get("digest")
    if not isinstance(digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None:
        raise ValueError("artifact lacks an authoritative SHA-256 digest")
    if type(data.get("size_in_bytes")) is not int or not 0 < data["size_in_bytes"] <= max_bytes:
        raise ValueError("artifact size exceeds the release bound")
    return {"id": identifier, "name": name, "digest": digest, "size_in_bytes": data["size_in_bytes"]}


_artifact = artifact_identity


def _find_artifact(run: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [data for data in _pages(api, f"actions/runs/{run['id']}/artifacts", "artifacts") if data.get("name") == name]
    if len(matches) != 1:
        raise ValueError(f"missing or ambiguous {name}; {_RECOVERY.format(workflow=POLICY.workflow_name)}")
    return _artifact(matches[0], run, name)


def _available_artifact(identifier: object) -> dict[str, Any]:
    artifact_id = _integer(identifier, "artifact ID")
    try:
        artifact = _object(api(f"actions/artifacts/{artifact_id}"), "artifact")
        if _integer(artifact.get("id"), "observed artifact ID") != artifact_id:
            raise ValueError("GitHub returned a different artifact ID")
        return artifact
    except subprocess.CalledProcessError as error:
        detail = _diagnostic(error.stderr or error.stdout or str(error))
        raise ValueError(
            f"immutable artifact {identifier} is unavailable (missing, expired or access denied): {detail}; inspect GitHub access/retention. {_RECOVERY.format(workflow=POLICY.workflow_name)}"
        ) from error


def _publish_distributions(
    destination: Path, contents: dict[str, bytes], *, evidence: tuple[Path, bytes] | None = None, recording: Mapping[Path, bytes] | None = None
) -> None:
    """Publish a new distribution directory and its optional proof with rollback."""
    if destination.exists() or destination.is_symlink() or destination.is_junction():
        raise FileExistsError(f"distribution destination already exists: {destination}")
    updates = {destination / name: payload for name, payload in contents.items()}
    if evidence is not None:
        path, payload = evidence
        if path in updates:
            raise ValueError("evidence must be separate from the distributions")
        updates[path] = payload
    _publish(tuple(updates.items()), creations=recording)


@dataclass(frozen=True, slots=True)
class ArtifactBackup:
    """Private staging directory, or the immutable original directory during replay."""

    directory: Path
    replay: bool


def _download_zip(repository: str, identifier: int, expected_size: int) -> bytes:
    endpoint = f"repos/{repository}/actions/artifacts/{identifier}/zip"
    with tempfile.TemporaryFile() as stream:

        def download() -> bytes:
            stream.seek(0)
            stream.truncate()
            subprocess.run([_GH_EXECUTABLE.get(), "api", endpoint], stdout=stream, stderr=subprocess.PIPE, check=True, timeout=_github_timeout(120))
            stream.seek(0)
            return stream.read(expected_size + 1)

        return retry_github_read(endpoint, download)


def download_artifact(
    repository: str,
    artifact: Mapping[str, Any],
    destination: Path,
    names: tuple[str, ...],
    *,
    optional_names: tuple[str, ...] = (),
    max_bytes: int = MAX_BYTES,
    max_expanded_bytes: int | None = None,
    backup: ArtifactBackup | None = None,
) -> None:
    """Retrieve one immutable ID, verify original ZIP digest, and extract flat files.

    Refuse links, directory entries, duplicates, aliases, extras and resource
    excesses before creating the destination. Only the declared optional names
    may be absent. Never call extractall on input.
    max_bytes bounds the ZIP; max_expanded_bytes defaults to that same limit.
    Retry transient HTTP transport failures at most twice for this immutable ID.
    A backup stores the exact ZIP in the private acceptance transaction. Replay
    verifies those saved bytes against the supplied live identity before extraction.
    """
    _repository(repository)
    _integer(max_bytes, "artifact byte limit")
    expanded_limit = max_bytes if max_expanded_bytes is None else _integer(max_expanded_bytes, "expanded artifact byte limit")
    allowed = names + optional_names
    if (
        not names
        or len({name.casefold() for name in allowed}) != len(allowed)
        or any(
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) is None
            or name.endswith(".")
            or re.fullmatch(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", name, flags=re.IGNORECASE)
            for name in allowed
        )
    ):
        raise ValueError("expected artifact names must be distinct portable plain filenames")
    identifier = _integer(artifact.get("id"), "artifact ID")
    expected_size = _integer(artifact.get("size_in_bytes"), "artifact size")
    if expected_size > max_bytes:
        raise ValueError("artifact size exceeds the release bound")
    if backup is not None and backup.replay:
        path = backup.directory / f"{identifier}.zip"
        if path.is_symlink() or not path.is_file():
            raise ValueError("the accepted artifact ZIP is missing or linked")
        with path.open("rb") as stream:
            payload = stream.read(expected_size + 1)
    else:
        payload = _download_zip(repository, identifier, expected_size)
    if len(payload) != expected_size or f"sha256:{_sha(payload)}" != artifact.get("digest"):
        raise ValueError("downloaded artifact ZIP size or SHA-256 differs from immutable API identity")
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            members = archive.infolist()
            found = {member.orig_filename for member in members}
            if len(members) != len(found) or not set(names) <= found <= set(allowed):
                optional = f" plus any of {optional_names}" if optional_names else ""
                raise ValueError(f"artifact must contain exactly {names}{optional}")
            if any(member.is_dir() or member.flag_bits & 1 or stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG) for member in members):
                raise ValueError("artifact entries must be regular, unencrypted files")
            if any(member.file_size <= 0 for member in members) or sum(member.file_size for member in members) > expanded_limit:
                raise ValueError("artifact expanded size exceeds the release bound")
            contents = {member.filename: archive.read(member) for member in members}
    except _IN_MEMORY_ARCHIVE_ERRORS as error:
        raise ValueError(f"invalid or unsupported artifact ZIP {identifier}: {error}") from error
    recording = None
    if backup is not None and not backup.replay:
        backup.directory.stat()  # Require the private recording directory before creating the destination.
        recording = {backup.directory / f"{identifier}.zip": payload}
    _publish_distributions(destination, contents, recording=recording)


def _distribution_member(name: str, paths: ArchivePaths, *, directory: bool) -> None:
    # Distribution inventories use canonical paths for their metadata locations.
    canonical = name.removesuffix("/") if directory else name
    if str(PurePosixPath(canonical)) != canonical:
        raise ValueError("distribution contains noncanonical member paths")
    paths.add(name, directory=directory)


def _distribution_metadata(payload: bytes, name: str, prefix: str) -> bytes:
    """Read the wheel or sdist package metadata after checking member types, inventory, and size bounds."""
    paths = ArchivePaths()
    content = None
    if name.endswith(".whl"):
        metadata_name = f"{prefix}.dist-info/METADATA"
        with zipfile.ZipFile(io.BytesIO(payload)) as wheel:
            members = wheel.infolist()
            if len(members) > 10000 or sum(entry.file_size for entry in members) > MAX_BYTES * 8:
                raise ValueError("wheel scan exceeds the release bound")
            for entry in members:
                _distribution_member(entry.orig_filename, paths, directory=entry.is_dir())
                if (
                    entry.orig_filename != entry.filename
                    or entry.flag_bits & 1
                    or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR)
                ):
                    raise ValueError("wheel members must be regular unencrypted files or directories")
                if entry.filename.endswith(".dist-info/METADATA"):
                    if entry.filename != metadata_name or not 0 < entry.file_size <= 1024 * 1024:
                        raise ValueError("wheel metadata inventory differs")
                    content = wheel.read(entry)
    else:
        with gzip.GzipFile(fileobj=io.BytesIO(payload)) as compressed:
            expanded = compressed.read(MAX_BYTES * 8 + 1)
        if len(expanded) > MAX_BYTES * 8:
            raise ValueError("sdist scan exceeds the release bound")
        with tarfile.open(fileobj=io.BytesIO(expanded), mode="r:") as sdist:
            for index, entry in enumerate(sdist):
                if index >= 10000:
                    raise ValueError("sdist scan exceeds the release bound")
                _distribution_member(entry.name, paths, directory=entry.isdir())
                if (
                    entry.sparse is not None
                    or not (entry.isfile() or entry.isdir())
                    or PurePosixPath(entry.name).parts[0] != prefix
                    or not 0 <= entry.size <= len(expanded) - entry.offset_data
                ):
                    raise ValueError("sdist must contain regular package files or directories")
                if entry.name == f"{prefix}/PKG-INFO":
                    if not entry.isfile() or not 0 < entry.size <= 1024 * 1024:
                        raise ValueError("sdist metadata inventory differs")
                    source = sdist.extractfile(entry)
                    if source is not None:
                        with source:
                            content = source.read()
    if content is None:
        raise ValueError("distribution package metadata is missing")
    return content


def _read_release_file(path: Path) -> bytes:
    """Read a bounded, nonempty regular file for release verification."""
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"release inputs must be bounded nonempty regular files: {path}")
    with path.open("rb") as source:
        payload = source.read(MAX_BYTES + 1)
    if not 0 < len(payload) <= MAX_BYTES:
        raise ValueError(f"release inputs must be bounded nonempty regular files: {path}")
    return payload


def _distribution_payloads(dist: Path, names: tuple[str, ...]) -> Iterator[tuple[str, bytes]]:
    """Require the exact named inventory and read each original file once."""
    if {path.name for path in dist.iterdir()} != set(names):
        raise ValueError(f"expected exactly these distributions: {', '.join(names)}")
    for name in names:
        yield name, _read_release_file(dist / name)


def verify_distributions(
    dist: Path, tag: str, *, package: str = "research-repo-tools", filenames: tuple[str, ...] | None = None, max_total_bytes: int | None = None
) -> dict[str, str]:
    """Check exact inventory, safe bounded archives and core package metadata.

    Return hashes of the very bytes inspected. This is an integrity check, not
    CI provenance. The default preserves this tooling package's original API.
    max_total_bytes optionally bounds the sum of the inspected distribution bytes.
    """
    if max_total_bytes is not None:
        _integer(max_total_bytes, "total distribution byte limit")
    names = distribution_names(tag, package=package, filenames=filenames)
    result = {}
    total = 0
    prefix = f"{_python_package(package)}-{tag[1:]}"
    for name, payload in _distribution_payloads(dist, names):
        total += len(payload)
        if max_total_bytes is not None and total > max_total_bytes:
            raise ValueError("distribution inventory exceeds the total byte bound")
        try:
            metadata = BytesParser().parsebytes(_distribution_metadata(payload, name, prefix))
        except _IN_MEMORY_ARCHIVE_ERRORS as error:
            raise ValueError("distribution is not a readable wheel or sdist") from error
        package_names = metadata.get_all("Name", [])
        if len(package_names) != 1 or _python_package(package_names[0]) != _python_package(package) or metadata.get_all("Version") != [tag[1:]]:
            raise ValueError("distribution package name or version differs from the release tag")
        result[name] = _sha(payload)
    return result


def _jobs(run: dict[str, Any]) -> list[dict[str, Any]]:
    return _pages(api, f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs", "jobs")


def _identity(run: dict[str, Any]) -> dict[str, Any]:
    run = _canonical_main_run(POLICY, run)
    return {key: run.get(key) for key in ("id", "run_attempt", "head_sha", "head_branch", "workflow_id", "path", "event")}


def _current(run: dict[str, Any], *, completed: bool = True) -> dict[str, Any]:
    identifier = _integer(run.get("id"), "recorded run ID")
    _integer(run.get("run_attempt"), "recorded run attempt")
    _commit(run.get("head_sha", ""))
    current = _object(api(f"actions/runs/{identifier}"), "run")
    validate_run(POLICY, current, run["head_sha"], api("actions/workflows/ci.yml"), completed=completed)
    if not _same_json(_identity(current), _identity(run)):
        raise ValueError("validation run or attempt changed during promotion; retry after inspecting current evidence")
    return current


def _remote_tag(tag: str, commit: str) -> None:
    data = _object(api(f"git/ref/tags/{tag}"), "remote tag")
    if data.get("ref") != f"refs/tags/{tag}":
        raise ValueError("remote tag reference differs")
    obj = _object(data.get("object"), "remote tag object")
    for _ in range(5):
        sha = _commit(obj.get("sha", ""))
        if obj.get("type") == "commit":
            if sha != commit:
                raise ValueError("remote release tag moved or resolves to another commit")
            return
        if obj.get("type") != "tag":
            break
        data = _object(api(f"git/tags/{sha}"), "annotated tag")
        if data.get("sha") != sha:
            break
        obj = _object(data.get("object"), "annotated tag object")
    raise ValueError("remote tag does not resolve to a bounded commit identity")


def verify_attestation(
    subject: Path,
    bundle: Path,
    commit: str,
    workflow: str,
    ref: str,
    run_id: int,
    attempt: int,
    *,
    repository: str,
    predicate: dict[str, Any] | None = None,
    predicate_type: str = "https://slsa.dev/provenance/v1",
    event: str = "push",
) -> None:
    """Use gh's cryptographic verification, then bind the signed invocation/event.

    The caller supplies trusted policy, not values learned from an unverified
    bundle. No source or build scripts execute in this operation.
    """
    _repository(repository)
    _commit(commit)
    valid_ref = (
        ref.startswith(("refs/heads/", "refs/tags/"))
        if event == "push"
        else event == "pull_request" and re.fullmatch(r"refs/pull/[1-9][0-9]*/merge", ref) is not None
    )
    if re.fullmatch(r"\.github/workflows/[A-Za-z0-9_-]+\.yml", workflow) is None or not valid_ref:
        raise ValueError("attestation requires an explicit workflow and source ref")
    _integer(run_id, "signed run ID")
    _integer(attempt, "signed run attempt")
    result = _json(
        gh(
            "attestation",
            "verify",
            str(subject),
            "--bundle",
            str(bundle),
            "--repo",
            repository,
            "--signer-workflow",
            f"{repository}/{workflow}",
            "--signer-digest",
            commit,
            "--source-digest",
            commit,
            "--source-ref",
            ref,
            "--deny-self-hosted-runners",
            "--predicate-type",
            predicate_type,
            "--format",
            "json",
        )
    )
    if not isinstance(result, list) or len(result) != 1:
        raise ValueError("expected exactly one verified attestation")
    verified = _object(_object(result[0], "verified attestation").get("verificationResult"), "verification result")
    certificate = _object(_object(verified.get("signature"), "verified signature").get("certificate"), "verified certificate")
    invocation = f"https://github.com/{repository}/actions/runs/{run_id}/attempts/{attempt}"
    if certificate.get("runInvocationURI") != invocation or certificate.get("buildTrigger") != event:
        raise ValueError("attestation certificate run, attempt or expected event differs")
    if predicate is not None and not _same_json(_object(verified.get("statement"), "verified statement").get("predicate"), predicate):
        raise ValueError("signed promotion predicate differs from the retained evidence")


def _signature(
    subject: Path, bundle: Path, commit: str, workflow: str, ref: str, run_id: int, attempt: int, *, predicate: dict[str, Any] | None = None
) -> None:
    verify_attestation(
        subject,
        bundle,
        commit,
        workflow,
        ref,
        run_id,
        attempt,
        repository=REPOSITORY,
        predicate=predicate,
        predicate_type=PROMOTION if predicate is not None else "https://slsa.dev/provenance/v1",
    )


def seal(run_id: int, attempt: int, artifact_id: int, output: Path) -> None:
    """After native CI, capture job/artifact identities for signing on main only."""
    run = api(f"actions/runs/{_integer(run_id, 'run ID')}")
    validate_run(POLICY, run, os.environ.get("GITHUB_SHA", ""), api("actions/workflows/ci.yml"), completed=False)
    if run["id"] != run_id or run["run_attempt"] != _integer(attempt, "attempt"):
        raise ValueError("seal run ID or attempt differs from the executing main run")
    jobs = validate_jobs(POLICY, run, _jobs(run))
    artifact = _artifact(_available_artifact(artifact_id), run, f"distributions-{attempt}")
    with tempfile.TemporaryDirectory() as temporary:
        dist = Path(temporary) / "dist"
        # Source version is read from this exact checkout, not a mutable ref/API.
        version = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        tag = f"v{version}"
        download_artifact(REPOSITORY, artifact, dist, distribution_names(tag))
        files = verify_distributions(dist, tag)
    _current(run, completed=False)
    manifest = {
        "schema": SCHEMA,
        "repository": REPOSITORY,
        "repository_id": run["repository"]["id"],
        "run": _identity(run),
        "jobs": jobs,
        "artifact": artifact,
        "version": version,
        "files": files,
    }
    replace_many({output: _bytes(manifest)})


def _executing_run(repository: str) -> dict[str, Any]:
    """Bind the runner environment to its current provider run and attempt."""
    if _repository(os.environ.get("GITHUB_REPOSITORY", "")) != repository:
        raise ValueError("executing repository differs from the expected repository")
    identifier = _integer(int(os.environ.get("GITHUB_RUN_ID", "0")), "run ID")
    attempt = _integer(int(os.environ.get("GITHUB_RUN_ATTEMPT", "0")), "attempt")
    run = _object(api(f"actions/runs/{identifier}", repository=repository), "executing run")
    if _object(run.get("repository"), "executing repository").get("full_name") != repository:
        raise ValueError("artifact validation run differs from the executing repository")
    if _integer(run.get("id"), "executing run ID") != identifier:
        raise ValueError("executing run ID differs from the runner environment")
    if _integer(run.get("run_attempt"), "executing attempt") != attempt:
        raise ValueError("validation attempt changed before artifact retrieval")
    return run


def consume(artifact_id: int, dist: Path) -> None:
    """Give each normal PR/main validator the exact producer's verified bytes."""
    repository = _repository(os.environ.get("GITHUB_REPOSITORY", ""))
    run = _executing_run(repository)
    attempt = run["run_attempt"]
    artifact = _artifact(api(f"actions/artifacts/{_integer(artifact_id, 'artifact ID')}", repository=repository), run, f"distributions-{attempt}")
    version = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    names = distribution_names(f"v{version}")
    with tempfile.TemporaryDirectory() as temporary:
        candidate = Path(temporary) / "dist"
        download_artifact(repository, artifact, candidate, names)
        verify_distributions(candidate, f"v{version}")
        _publish_distributions(dist, {name: (candidate / name).read_bytes() for name in names})


def _validate_evidence(document: dict[str, Any], tag: str, commit: str, dist: Path, *, require_tag: bool = True) -> None:
    """Recheck signed original validation and live attempt association, never rebuild."""
    if document.get("tag") != tag or document.get("commit") != commit:
        raise ValueError("promotion evidence tag or commit differs")
    manifest_text, bundle_text = document.get("manifest"), document.get("validation_bundle")
    if not isinstance(manifest_text, str) or not isinstance(bundle_text, str):
        raise ValueError("validation manifest and bundle must retain original UTF-8 bytes")
    manifest = _object(_json(manifest_text), "validation manifest")
    if manifest.get("schema") != SCHEMA or manifest.get("repository") != REPOSITORY or manifest.get("version") != tag[1:]:
        raise ValueError("validation manifest schema, repository or version differs")
    run = _current(_object(manifest.get("run"), "validation manifest run"))
    if run["head_sha"] != commit or _integer(manifest.get("repository_id"), "signed repository ID") != run["repository"]["id"]:
        raise ValueError("validation manifest source association differs")
    if not _same_json(validate_jobs(POLICY, run, _jobs(run)), manifest.get("jobs")):
        raise ValueError("validation results changed or belong to another attempt")
    if manifest.get("files") != verify_distributions(dist, tag):
        raise ValueError("distribution bytes differ from signed main validation")
    artifact = _object(manifest.get("artifact"), "signed distribution artifact")
    if not _same_json(_artifact(_available_artifact(artifact.get("id")), run, f"distributions-{run['run_attempt']}"), artifact):
        raise ValueError("origin artifact identity changed")
    evidence = _object(document.get("evidence_artifact"), "signed validation evidence artifact")
    if not _same_json(_artifact(_available_artifact(evidence.get("id")), run, f"validated-evidence-{run['run_attempt']}"), evidence):
        raise ValueError("validation evidence artifact identity changed")
    sealing = [job for job in _jobs(run) if job.get("name") == "release-evidence"]
    if (
        len(sealing) != 1
        or sealing[0].get("status") != "completed"
        or sealing[0].get("conclusion") != "success"
        or _integer(sealing[0].get("run_attempt"), "sealing job attempt") != run["run_attempt"]
    ):
        raise ValueError("main validation evidence job did not succeed in the selected attempt")
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary)
        (path / MANIFEST).write_bytes(manifest_text.encode("utf-8"))
        (path / VALIDATION_BUNDLE).write_bytes(bundle_text.encode("utf-8"))
        _signature(path / MANIFEST, path / VALIDATION_BUNDLE, commit, POLICY.workflow, "refs/heads/main", run["id"], run["run_attempt"])
    if require_tag:
        _remote_tag(tag, commit)
    _current(run)


def _retrieve_evidence(
    tag: str, commit: str, dist: Path, *, attempts: int, interval: int, backup: ArtifactBackup | None = None, expected: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Share exact signed main validation between local inspection and promotion."""
    distribution_names(tag)
    _commit(commit)
    if backup is None:
        _remote_tag(tag, commit)
    if expected is None:
        run = select_main_run(POLICY, commit, api, attempts=attempts, interval=interval)
    else:
        run = _current(_object(expected.get("run"), "accepted main-push run"))
        if run["head_sha"] != commit:
            raise ValueError("accepted evidence belongs to another release commit")
    validate_jobs(POLICY, run, _jobs(run))
    artifact = _find_artifact(run, f"distributions-{run['run_attempt']}")
    proof = _find_artifact(run, f"validated-evidence-{run['run_attempt']}")
    if expected is not None and (not _same_json(artifact, expected.get("artifact")) or not _same_json(proof, expected.get("evidence_artifact"))):
        raise ValueError("hosted artifact identity differs from the original pre-tag acceptance")
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "evidence"
        download_artifact(REPOSITORY, proof, path, (MANIFEST, VALIDATION_BUNDLE), backup=backup)
        document = {
            "tag": tag,
            "commit": commit,
            "manifest": (path / MANIFEST).read_bytes().decode("utf-8"),
            "validation_bundle": (path / VALIDATION_BUNDLE).read_bytes().decode("utf-8"),
            "evidence_artifact": proof,
        }
    manifest = _json(document["manifest"])
    manifest_run = _canonical_main_run(POLICY, _object(manifest.get("run"), "validation manifest run"))
    if manifest.get("artifact") != artifact or not _same_json(manifest_run, _identity(run)):
        raise ValueError("signed validation does not describe the selected run and artifact")
    download_artifact(REPOSITORY, artifact, dist, distribution_names(tag), backup=backup)
    _validate_evidence(document, tag, commit, dist, require_tag=backup is None)
    return document


def _checkout_identity(root: Path) -> tuple[str, str]:
    executable, environment = git_context(root)

    def git_bytes(args: list[str]) -> bytes:
        return subprocess.run([str(executable), *args], cwd=root, env=environment, check=True, capture_output=True, timeout=30).stdout

    def git(*args: str) -> str:
        return git_bytes([*READ_ONLY_OPTIONS, *args]).decode("utf-8").strip()

    if Path(git("rev-parse", "--show-toplevel")).resolve() != root.resolve():
        raise ValueError("release evidence requires the repository root")
    commit = _commit(git("rev-parse", "HEAD"))
    try:
        require_checkout(commit, git_bytes, executable=executable)
    except ValueError as error:
        raise ValueError(f"release evidence requires a clean checkout: {error}") from error
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    if project["name"] != "research-repo-tools":
        raise ValueError("release evidence requires the research-repo-tools package")
    tag = f"v{project['version']}"
    distribution_names(tag)
    return tag, commit


def inspect_evidence(root: Path) -> dict[str, Any]:
    """Inspect this clean checkout's signed distributions without persistent writes."""
    tag, commit = _checkout_identity(root)
    with tempfile.TemporaryDirectory(prefix="research-repo-tools-evidence-") as temporary:
        document = _retrieve_evidence(tag, commit, Path(temporary) / "dist", attempts=1, interval=0)
        if _checkout_identity(root) != (tag, commit):
            raise ValueError("checkout changed during evidence inspection; retry from the reviewed release commit")
    manifest = _json(document["manifest"])
    return {
        "tag": tag,
        "commit": commit,
        "run": manifest["run"],
        "artifact": manifest["artifact"],
        "evidence_artifact": document["evidence_artifact"],
        "files": manifest["files"],
    }


def promote(tag: str, commit: str, dist: Path, evidence: Path, *, attempts: int = _DEFAULT_WAIT_ATTEMPTS, interval: int = _DEFAULT_WAIT_INTERVAL) -> None:
    """Collect release-promotion evidence bound to the selected tag, commit, and workflow attempt."""
    promotion_run = _integer(int(os.environ.get("GITHUB_RUN_ID", "0")), "promotion run")
    promotion_attempt = _integer(int(os.environ.get("GITHUB_RUN_ATTEMPT", "0")), "promotion attempt")
    with tempfile.TemporaryDirectory() as temporary:
        candidate = Path(temporary) / "dist"
        document = _retrieve_evidence(tag, commit, candidate, attempts=attempts, interval=interval)
        document.update(promotion_run=promotion_run, promotion_attempt=promotion_attempt)
        contents = {name: (candidate / name).read_bytes() for name in distribution_names(tag)}
        _publish_distributions(dist, contents, evidence=(evidence, _bytes(document)))
    manifest = _json(document["manifest"])
    artifact, run = manifest["artifact"], manifest["run"]
    print(
        f"Reused {artifact['id']} ({artifact['digest']}) from {REPOSITORY}/actions/runs/{run['id']}/attempts/{run['run_attempt']}; no build or test matrix ran during promotion."
    )


def require_release(release: dict[str, Any], tag: str, *, draft: bool) -> None:
    """Require a stable release for the exact tag in the requested draft state."""
    _object(release, "release")
    if release.get("tag_name") != tag or release.get("draft") is not draft or release.get("prerelease") is not False:
        raise ValueError(f"expected {'draft' if draft else 'published'} stable release for {tag}")


def _release_identity(release: dict[str, Any]) -> dict[str, Any]:
    """Exclude mutable download counters; retain every publication input."""
    assets = _object(release, "release").get("assets")
    if not isinstance(assets, list) or any(not isinstance(asset, dict) for asset in assets):
        raise ValueError("release assets must be an array of objects")
    return {
        **{key: release.get(key) for key in ("id", "tag_name", "target_commitish", "draft", "prerelease", "immutable", "body")},
        "assets": [
            {key: asset.get(key) for key in ("id", "name", "size", "state", "digest", "updated_at")}
            for asset in sorted(assets, key=lambda item: _integer(item.get("id"), "release asset ID"))
        ],
    }


def stage(tag: str, dist: Path, bundle: Path, evidence: Path) -> None:
    """Stage verified assets, keeping the signed attachment for inspection after a remote failure."""
    document = _object(_json(_read_release_file(evidence)), "promotion evidence")
    attachment = dist.parent / BUNDLE
    if os.path.lexists(attachment):
        raise FileExistsError(f"release attachment already exists: {attachment}. Inspect it and the GitHub release for {tag} before retrying.")
    with tempfile.TemporaryDirectory(prefix="research-release-upload-") as temporary:
        root = Path(temporary)
        snapshot = root / "dist"
        snapshot.mkdir()
        for name, payload in _distribution_payloads(dist, distribution_names(tag)):
            (snapshot / name).write_bytes(payload)
        signature = root / "promotion.sigstore.json"
        signature.write_bytes(_read_release_file(bundle))
        _stage_snapshot(tag, snapshot, signature, document, attachment)


def _stage_snapshot(tag: str, dist: Path, bundle: Path, document: dict[str, Any], attachment: Path) -> None:
    """Retain a signed envelope locally before uploading the verified private copies."""
    commit = _commit(document.get("commit", ""))
    run_id = _integer(document.get("promotion_run"), "promotion run ID")
    attempt = _integer(document.get("promotion_attempt"), "promotion attempt")
    _validate_evidence(document, tag, commit, dist)
    for name in distribution_names(tag):
        _signature(
            dist / name,
            bundle,
            commit,
            ".github/workflows/prepare-release.yml",
            f"refs/tags/{tag}",
            run_id,
            attempt,
            predicate=document,
        )
    pages = _json(gh("api", "--paginate", "--slurp", f"repos/{REPOSITORY}/releases?per_page=100"))
    if not isinstance(pages, list) or not pages or any(not isinstance(page, list) for page in pages):
        raise ValueError("GitHub releases require paginated arrays")
    matches = []
    for page in pages:
        for record in page:
            release = _object(record, "listed release")
            if not isinstance(release.get("tag_name"), str) or not release["tag_name"]:
                raise ValueError("listed release requires a tag name")
            if release["tag_name"] == tag:
                matches.append(release)
    if len(matches) > 1:
        raise ValueError("multiple releases name the target tag")
    if matches:
        require_release(matches[0], tag, draft=True)
        if matches[0].get("assets") != []:
            raise ValueError("draft already has assets; inspect the draft and compare its assets with the signed evidence before retrying")
    _remote_tag(tag, commit)
    # --notes-from-tag requires gh to infer its repository from local context.
    if not matches and gh("repo", "view", "--json", "url", "--jq", ".url").strip().casefold() != f"https://github.com/{REPOSITORY}".casefold():
        raise ValueError("draft creation requires the selected GitHub repository to match the promotion evidence")
    envelope = _bytes({"schema": PROMOTION, "evidence": document, "promotion_bundle": bundle.read_bytes().decode("utf-8")})
    if len(envelope) > MAX_BYTES:
        raise ValueError("release attachment exceeds the verification byte limit")
    upload = dist.parent / BUNDLE
    upload.write_bytes(envelope)
    _publish_new_file(attachment, envelope)
    try:
        if not matches:
            gh("release", "create", tag, "--draft", "--verify-tag", "--title", tag, "--notes-from-tag")
        # gh interprets '#' in an asset argument as the start of its display label.
        gh("release", "upload", tag, "--repo", REPOSITORY, *(f"{dist.name}/{name}" for name in distribution_names(tag)), upload.name, cwd=upload.parent)
    except BaseException as error:
        error.add_note(f"Inspect {attachment} and the GitHub release for {tag}, including any uploaded assets, before retrying.")
        raise
    print(f"Draft {tag} contains the same validated wheel/sdist and signed main-validation plus promotion provenance. Review before publishing.")


def verify(event: dict[str, Any], commit: str, output: Path) -> None:
    """Validate the published release event and its signed assets before writing the retained proof."""
    _object(event, "event")
    repository = _object(event.get("repository"), "event.repository")
    if event.get("action") != "published" or repository.get("full_name") != REPOSITORY:
        raise ValueError("expected a published release event from the owning repository")
    _commit(commit)
    released = _object(event.get("release"), "event.release")
    tag = _stable_tag(released.get("tag_name"))
    require_release(released, tag, draft=False)
    release_id = _integer(released.get("id"), "release ID")
    _verify_release_assets(tag, commit, release_id, output=output)
    print(f"Verified main-validation and promotion provenance for {tag} at {commit}; ready for the approval-gated upload.")


def _verify_release_assets(
    tag: str, commit: str, release_id: int, *, output: Path | None = None, collect_files: MutableMapping[str, bytes] | None = None
) -> tuple[dict[str, Any], frozenset[tuple[str, int, int, str]]]:
    """Authenticate the draft inventory or retain distributions from an immutable published release."""
    names = distribution_names(tag)
    _remote_tag(tag, commit)
    current = _release_identity(api(f"releases/{release_id}"))
    require_release(current, tag, draft=output is None)
    if output is not None and current["immutable"] is not True:
        raise ValueError("PyPI publication requires an immutable GitHub Release")
    assets = current["assets"]
    if (
        _integer(current.get("id"), "release ID") != release_id
        or len(assets) != 3
        or any(not isinstance(asset.get("name"), str) for asset in assets)
        or {asset["name"] for asset in assets} != {*names, BUNDLE}
    ):
        raise ValueError("release must contain exactly the wheel, sdist, and signed provenance")
    identifiers = [_integer(asset.get("id"), "release asset ID") for asset in assets]
    if len(set(identifiers)) != 3:
        raise ValueError("release asset IDs must be unique")
    for asset in assets:
        if (
            asset.get("state") != "uploaded"
            or _integer(asset.get("size"), "release asset size") > MAX_BYTES
            or not isinstance(asset.get("digest"), str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", asset["digest"]) is None
        ):
            raise ValueError("release assets must be uploaded with bounded sizes and SHA-256 digests")
    if output is not None and os.path.lexists(output.parent / BUNDLE):
        raise FileExistsError(f"release proof already exists: {output.parent / BUNDLE}")
    with tempfile.TemporaryDirectory() as temporary:
        candidate = Path(temporary) / "dist"
        candidate.mkdir()
        bundle = Path(temporary) / BUNDLE
        for asset in assets:
            target = bundle if asset["name"] == BUNDLE else candidate / asset["name"]
            endpoint = f"repos/{REPOSITORY}/releases/assets/{asset['id']}"
            with target.open("xb") as stream:

                def download() -> None:
                    stream.seek(0)
                    stream.truncate()
                    subprocess.run(
                        [_GH_EXECUTABLE.get(), "api", endpoint, "-H", "Accept: application/octet-stream"],
                        stdout=stream,
                        stderr=subprocess.PIPE,
                        check=True,
                        timeout=120,
                    )

                retry_github_read(endpoint, download)
            if target.stat().st_size != asset["size"] or f"sha256:{_sha(target.read_bytes())}" != asset["digest"]:
                raise ValueError("downloaded release asset differs from its authoritative digest")
        envelope = _object(_json(bundle.read_bytes()), "promotion envelope")
        if envelope.get("schema") != PROMOTION:
            raise ValueError("expected signed validation and release-promotion provenance")
        document = _object(envelope.get("evidence"), "promotion evidence")
        signed = Path(temporary) / "promotion.sigstore.json"
        promotion_bundle = envelope.get("promotion_bundle")
        if not isinstance(promotion_bundle, str) or not promotion_bundle:
            raise ValueError("promotion envelope requires a nonempty signature bundle")
        run_id = _integer(document.get("promotion_run"), "promotion run ID")
        attempt = _integer(document.get("promotion_attempt"), "promotion attempt")
        signed.write_bytes(promotion_bundle.encode("utf-8"))
        for name in names:
            _signature(
                candidate / name,
                signed,
                commit,
                ".github/workflows/prepare-release.yml",
                f"refs/tags/{tag}",
                run_id,
                attempt,
                predicate=document,
            )
        _validate_evidence(document, tag, commit, candidate)
        if not _same_json(_release_identity(api(f"releases/{release_id}")), current):
            raise ValueError("release metadata or assets changed during verification; inspect before retrying")
        if output is not None:
            _publish_distributions(output, {name: (candidate / name).read_bytes() for name in names}, evidence=(output.parent / BUNDLE, bundle.read_bytes()))
        if collect_files is not None:
            collect_files.update({name: (candidate / name).read_bytes() for name in names})
            collect_files[BUNDLE] = bundle.read_bytes()
    inventory = frozenset((asset["name"], asset["id"], asset["size"], asset["digest"].removeprefix("sha256:")) for asset in assets)
    return document, inventory


_diagnostic = redact_release_diagnostic


def main() -> int:
    """Run the validation workflow helper and report expected failures as exit status one."""
    parser = CommandParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("consume")
    command.add_argument("--artifact", type=int, required=True)
    command.add_argument("--dist", type=Path, default=Path("dist"))
    command = commands.add_parser("evidence", help="inspect the clean checkout's retained signed distributions without rebuilding or uploading")
    command.add_argument("--format", choices=("json", "summary"), default="json", help="presentation only; JSON remains the automation default")
    command = commands.add_parser("promote")
    command.add_argument("tag")
    command.add_argument("--commit", default=os.environ.get("GITHUB_SHA", ""))
    command.add_argument("--dist", type=Path, default=Path("dist"))
    command.add_argument("--evidence", type=Path, default=Path("promotion.json"))
    command.add_argument("--attempts", type=int, default=_DEFAULT_WAIT_ATTEMPTS, help="maximum validation polls (default: 241)")
    command.add_argument("--interval", type=int, default=_DEFAULT_WAIT_INTERVAL, help="seconds between validation polls (default: 30)")
    command = commands.add_parser("seal")
    command.add_argument("--run", type=int, default=os.environ.get("GITHUB_RUN_ID", "0"))
    command.add_argument("--attempt", type=int, default=os.environ.get("GITHUB_RUN_ATTEMPT", "0"))
    command.add_argument("--artifact", type=int, required=True)
    command.add_argument("--output", type=Path, default=Path(MANIFEST))
    command = commands.add_parser("stage")
    command.add_argument("tag")
    command.add_argument("--dist", type=Path, default=Path("dist"))
    command.add_argument("--bundle", type=Path, required=True)
    command.add_argument("--evidence", type=Path, default=Path("promotion.json"))
    command = commands.add_parser("verify")
    command.add_argument("--event", type=Path, default=Path(os.environ.get("GITHUB_EVENT_PATH", "event.json")))
    command.add_argument("--commit", default=os.environ.get("GITHUB_SHA", ""))
    command.add_argument("--output", type=Path, default=Path("verified-dist"))
    args = parser.parse_args()
    try:
        if args.command == "consume":
            consume(args.artifact, args.dist)
        elif args.command == "evidence":
            result = inspect_evidence(Path.cwd())
            if args.format == "summary":
                print(console_text(render_distribution_summary(result), sys.stdout), end="")
            else:
                write_stdout(_bytes(result))
        elif args.command == "seal":
            seal(args.run, args.attempt, args.artifact, args.output)
        elif args.command == "promote":
            promote(args.tag, args.commit, args.dist, args.evidence, attempts=args.attempts, interval=args.interval)
        elif args.command == "stage":
            stage(args.tag, args.dist, args.bundle, args.evidence)
        else:
            verify(_json(args.event.read_bytes()), args.commit, args.output)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, zipfile.BadZipFile, tarfile.TarError, ExceptionGroup) as error:
        print(console_text(f"Release assets failed: {_diagnostic(format_exception_diagnostics(error))}", sys.stderr), file=sys.stderr)
        return 1
    return 0
