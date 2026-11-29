"""Dispatch one reviewed registry deployment and recover its original approval run."""

import argparse
import json
import os
from dataclasses import asdict
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from research_repo_tools.config import Config
from research_repo_tools.evidence import _digest, _object, deterministic_json, sha256
from research_repo_tools.files import _publish_new_file
from research_repo_tools.process import run_command_bytes, run_safe_command
from research_repo_tools.published_event import PublishedEventPolicy, PublishedEventSelection, verify_published_candidate, verify_published_event
from research_repo_tools.registry import lookup_version
from research_repo_tools.release_assets import GitHubRelease, ReleaseTarget, parse_release_target
from research_repo_tools.release_publishing import _compare_crate, _settings, check_reviewed_release, validate_event
from research_repo_tools.release_staging import _read, verify_published_inventory
from research_repo_tools.release_validation import ValidationPolicy, _integer, _workflow_identity, api, parse_release_json, read_pages
from research_repo_tools.release_workflow import _configuration, _digest_file, _owner, _retain, _verify

__all__: list[str] = []


def _policy(settings: Config) -> PublishedEventPolicy:
    from research_repo_tools.release_interfaces import load_published_event_policy

    config = _configuration(settings)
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
    cargo = publishing.registry == "crates-io"
    workflow = "publish-crates.yml" if cargo else "publish.yml"
    validation = ValidationPolicy(
        publishing.repository,
        f".github/workflows/{workflow}",
        "Publish to crates.io" if cargo else "Publish to PyPI",
        (("published-release", ("Verify published release", "Retain published release receipt")),),
        runner_labels=(("published-release", ("ubuntu-24.04",)),),
    )
    return PublishedEventPolicy(validation, benchmark_asset=config.get("benchmark-asset"))


def _name(settings: Config) -> str:
    return "crates.io" if _settings(settings).registry == "crates-io" else "PyPI"


def _runs(target: ReleaseTarget, workflow: str, event: str, title: str) -> list[dict[str, Any]]:
    read = partial(api, repository=target.repository)
    runs = read_pages(read, f"actions/workflows/{workflow}/runs?event={event}&head_sha={target.commit}", "workflow_runs")
    return [run for run in runs if run.get("display_title") == title]


def _selection(policy: PublishedEventPolicy, target: ReleaseTarget) -> PublishedEventSelection:
    title = policy.display_title.replace("{tag}", target.tag).replace("{release_id}", str(target.release_id))
    workflow = Path(policy.validation.workflow).name
    runs = _runs(target, workflow, "release", title)
    if len(runs) != 1:
        raise ValueError("expected one original published-release event; inspect its run before dispatch")
    run = _integer(runs[0].get("id"), "run ID")
    attempt = _integer(runs[0].get("run_attempt"), "attempt")
    read = partial(api, repository=target.repository)
    assets = read_pages(read, f"actions/runs/{run}/artifacts", "artifacts")
    matches = [a for a in assets if a.get("name") == f"{policy.artifact_prefix}-{run}-{attempt}"]
    if len(matches) != 1:
        raise ValueError("expected one original published-event receipt artifact")
    artifact = matches[0]
    selected = PublishedEventSelection(run, attempt, _integer(artifact.get("id"), "artifact ID"), artifact["digest"])
    verify_published_event(policy, target, selected, read)
    return selected


def _history(policy: PublishedEventPolicy, target: ReleaseTarget, title: str) -> list[dict[str, Any]]:
    validation = policy.validation
    workflow = Path(validation.workflow).name
    workflow_id = _workflow_identity(validation.workflow, validation.workflow_name, api(f"actions/workflows/{workflow}", repository=target.repository))
    history = _runs(target, workflow, "workflow_dispatch", title)
    for run in history:
        if (
            run.get("event") != "workflow_dispatch"
            or run.get("head_branch") != target.tag
            or run.get("head_sha") != target.commit
            or run.get("workflow_id") != workflow_id
            or run.get("repository", {}).get("full_name") != target.repository
        ):
            raise ValueError("registry dispatch history conflicts with the reviewed release")
        _integer(run.get("id"), "dispatch ID")
        _integer(run.get("run_attempt"), "dispatch attempt")
    if len({run["id"] for run in history}) != len(history):
        raise ValueError("duplicate registry dispatch run IDs")
    return sorted(history, key=lambda run: run["id"])


def _retryable(target: ReleaseTarget, history: list[dict[str, Any]], failed_run: int) -> None:
    if not history or history[-1]["id"] != failed_run:
        raise ValueError("recovery requires the latest failed dispatch ID")
    read = partial(api, repository=target.repository)
    for run in history:
        if (run.get("status"), run.get("conclusion")) != ("completed", "failure"):
            raise ValueError("inspect the existing registry run before attempting another dispatch")
        for attempt in range(1, run["run_attempt"] + 1):
            jobs = read_pages(read, f"actions/runs/{run['id']}/attempts/{attempt}/jobs", "jobs")
            if any((job.get("run_id"), job.get("run_attempt"), job.get("status")) != (run["id"], attempt, "completed") for job in jobs):
                raise ValueError("incomplete registry dispatch job history")
            if [j["conclusion"] for j in jobs if j.get("name") == "verify"] != ["failure"] or [j["conclusion"] for j in jobs if j.get("name") == "publish"] != [
                "skipped"
            ]:
                raise ValueError("registry recovery requires failed verification and a skipped publisher")


def _dispatch(settings: Config, target: ReleaseTarget, workflow: str, inputs: dict[str, str], journal: Path) -> None:
    # Measure the serialized inputs exactly as they will appear in the POST.
    serialized = json.dumps(inputs, ensure_ascii=False, separators=(",", ":"))
    if len(serialized) > 65_535:
        raise ValueError("workflow dispatch inputs exceed GitHub's 65,535-character limit")
    request = json.dumps({"ref": target.tag, "inputs": inputs}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    # Claim before sending. An interrupted request may already have launched a run.
    # Reconcile the provider history before an operator clears a failed claim.
    try:
        _publish_new_file(journal, request)
    except FileExistsError:
        raise ValueError(f"dispatch outcome is uncertain; inspect workflow history and the original request at {journal}") from None
    response = run_command_bytes(
        "gh",
        ["api", "--method", "POST", f"repos/{target.repository}/actions/workflows/{workflow}/dispatches", "--input", "-"],
        input=request,
        cwd=settings.root,
    )
    print(f"Dispatched {workflow} for release {target.release_id} at {target.tag}.")
    if response.stdout.strip():
        print(response.stdout.decode("utf-8").strip())


def benchmarks(settings: Config, target: ReleaseTarget, state: Path, config: dict[str, str]) -> None:
    if "benchmark-workflow" not in config:
        print("This release has no benchmark attachment.")
        return
    workflow = config["benchmark-workflow"]
    if Path(workflow).name != workflow:
        raise ValueError("benchmark workflow must be a workflow filename")
    transfer = _read(state / "transfer.json", 1024 * 1024)
    _dispatch(settings, target, workflow, {"tag": target.tag, "transfer": transfer.decode(), "digest": sha256(transfer)}, state / "benchmark-dispatch.json")


def upload(settings: Config, target: ReleaseTarget, state: Path, *, failed_run: int | None = None) -> None:
    publishing = _settings(settings)
    transfer = _read(state / "transfer.json", 1024 * 1024)
    digest = _digest_file(state / "reviewed.sha256")
    verify_published_inventory(settings.root, target, transfer, transfer_sha256=digest)
    present = lookup_version(publishing.registry, publishing.package, target.tag[1:]).present
    if present:
        _verify(settings, target, state, attempts=1, interval=0)
        print(f"Verified the published {_name(settings)} version {target.tag[1:]}.")
        return
    policy = _policy(settings)
    history = _history(policy, target, f"Publish {target.tag} to {_name(settings)}")
    if failed_run is not None:
        _retryable(target, history, failed_run)
    elif history:
        latest = history[-1]
        url = f"https://github.com/{target.repository}/actions/runs/{latest['id']}"
        if latest.get("status") in {"requested", "queued", "pending", "waiting", "in_progress"}:
            print(f"Continue the existing registry deployment at {url}")
            return
        raise ValueError(f"inspect the completed registry run and registry before retrying: {url}")
    selected = _selection(policy, target)
    proof = {**asdict(selected), "transfer": digest}
    if policy.benchmark_asset:
        proof.update(
            acceptance=sha256(_read(state / "acceptance.json", 1024 * 1024)),
            acquisition=_digest_file(_owner(state) / "acquisition.sha256"),
            publication=_digest_file(_owner(state) / "publication.sha256"),
        )
    else:
        proof["native"] = parse_release_json(_read(state / "evidence" / "selection.json", 1024 * 1024))
    _retain(state / "published-event.json", deterministic_json(asdict(selected)))
    inputs = {"tag": target.tag, "transfer": transfer.decode(), "proof": deterministic_json(proof).decode()}
    _dispatch(settings, target, Path(policy.validation.workflow).name, inputs, state / (f"dispatch-after-{failed_run}.json" if failed_run else "dispatch.json"))


def _tools(root: Path) -> dict[str, str]:
    return {tool: run_safe_command(tool, flags, cwd=root).stdout.strip() for tool, flags in (("cargo", ["--version"]), ("rustc", ["--version", "--verbose"]))}


def _native_files(settings: Config, target: ReleaseTarget, release: GitHubRelease, native: object, archive: Path | None) -> dict[str, bytes]:
    from research_repo_tools import release_validation
    from research_repo_tools.release_evidence import verify_release_evidence
    from research_repo_tools.release_interfaces import load_evidence_policy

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
        policy = load_evidence_policy(settings.path(_configuration(settings).get("native-policy", "tooling/release-evidence.toml")))
        publishing = _settings(settings)
        required = "cargo-archive" if publishing.registry == "crates-io" else "python-distributions"
        if (
            policy.validation.repository != target.repository
            or not publishing.matches_package(policy.package)
            or policy.guarantee != required
            or policy.signing_job is None
        ):
            raise ValueError("dispatch requires signed native package evidence matching the configured repository and registry")
        if policy.distributions is not None and policy.distributions.index_url != "https://pypi.org":
            raise ValueError("Python dispatch requires evidence for the configured PyPI destination")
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
    publishing = _settings(settings)
    policy = _policy(settings)
    if os.environ.get("GITHUB_REPOSITORY") != publishing.repository:
        raise ValueError("unexpected workflow repository")
    event = _object(parse_release_json(_read(Path(os.environ["GITHUB_EVENT_PATH"]), 1024 * 1024)), "workflow event")
    commit = os.environ["GITHUB_SHA"]
    ref = os.environ["GITHUB_REF"]
    if args.operation == "event-receipt":
        if os.environ["GITHUB_EVENT_NAME"] != "release" or os.environ["GITHUB_RUN_ATTEMPT"] != "1":
            raise ValueError("expected original published release event")
        source = validate_event(event, publishing.repository, commit, ref)
        observed = check_reviewed_release(settings, source.tag, event=source, require_crate_asset=publishing.registry == "crates-io")
        if not observed.immutable:
            raise ValueError("registry dispatch requires an immutable release")
        receipt = dict(
            repository=publishing.repository, tag=source.tag, commit=commit, release_id=source.release_id, run=os.environ["GITHUB_RUN_ID"], attempt="1"
        )
        if policy.benchmark_asset:
            digests = {name: digest for name, _, _, digest in observed.assets}
            receipt.update(
                crate_sha256=_digest(digests.get(f"{publishing.package}-{source.tag[1:]}.crate"), "published crate"),
                acceptance_sha256=_digest(digests.get(policy.acceptance_asset), "published acceptance"),
            )
        _retain(args.output, deterministic_json(receipt))
        return
    if os.environ["GITHUB_EVENT_NAME"] != "workflow_dispatch" or os.environ["GITHUB_RUN_ATTEMPT"] != "1":
        raise ValueError("expected original registry workflow dispatch")
    inputs = _object(event.get("inputs"), "registry dispatch inputs", {"tag", "transfer", "proof"})
    serialized, selected = inputs["transfer"], inputs["proof"]
    if not isinstance(serialized, str) or not isinstance(selected, str):
        raise ValueError("registry dispatch requires the original serialized transfer and proof")
    transfer = serialized.encode("utf-8")
    target = parse_release_target(deterministic_json(parse_release_json(transfer)["target"]))
    if (publishing.repository, ref, commit, inputs["tag"]) != (target.repository, f"refs/tags/{target.tag}", target.commit, target.tag):
        raise ValueError("registry dispatch assertions differ from the release target")
    proof = parse_release_json(selected)
    digest = _digest(proof.get("transfer"), "reviewed transfer digest")
    release = verify_published_inventory(settings.root, target, transfer, transfer_sha256=digest)
    archive = None
    if publishing.registry == "crates-io":
        if args.target_dir is None:
            raise ValueError("registry approval requires the exact Cargo packaging directory")
        archive = _compare_crate(settings, target.tag, args.target_dir)
    files: dict[str, bytes] = {}
    if policy.benchmark_asset:
        from research_repo_tools.release_interfaces import load_evidence_policy

        if archive is None:
            raise ValueError("benchmark candidate approval requires reproduced crate bytes")
        native = load_evidence_policy(settings.path(_configuration(settings).get("native-policy", "tooling/release-evidence.toml")))
        verify_published_candidate(
            settings,
            policy,
            target,
            transfer,
            proof,
            native,
            reproduced_archive=archive,
            reproduced_tools=_tools(settings.root),
        )
    else:
        verify_published_event(
            policy,
            target,
            PublishedEventSelection(proof["run"], proof["attempt"], proof["artifact"], proof["digest"]),
            partial(api, repository=target.repository),
        )
        check_reviewed_release(settings, target.tag, target=target, require_crate_asset=publishing.registry == "crates-io")
        files = _native_files(settings, target, release, proof.get("native"), archive)
    if args.output is not None:
        from research_repo_tools.files import publish_directory

        if publishing.registry != "pypi":
            raise ValueError("distribution output requires a Python release")
        if not any(name.endswith(".whl") for name in files) or not any(name.endswith(".tar.gz") for name in files):
            raise ValueError("expected the signed Python wheel and source distribution")
        with publish_directory(args.output) as stage:
            for name, data in files.items():
                (stage / name).write_bytes(data)
            verify_published_inventory(settings.root, target, transfer, transfer_sha256=digest)
    if lookup_version(publishing.registry, publishing.package, target.tag[1:]).present:
        raise ValueError("registry version already exists; verify its checksum before recovery")
