"""Verify the original hosted benchmark dispatch and retained staged acquisition."""

import argparse
import os
import re
import subprocess
import time
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from research_repo_tools.candidate_reuse import (
    CandidatePolicy,
    _verify_candidate_release,
    acquisition_assertion_digest,
    parse_candidate_policy,
    verify_candidate_archive,
)
from research_repo_tools.config import Config
from research_repo_tools.evidence import Evidence, _digest, _object, deterministic_json, sha256
from research_repo_tools.published_event import _render_asset_name
from research_repo_tools.release_assets import ReleaseTarget, _observe_release_target, _require_reviewed_inventory, parse_release_target
from research_repo_tools.release_interfaces import _checkout, _native_policy_bytes, _parse_evidence_policy, _registry_evidence_policy
from research_repo_tools.release_publishing import _settings
from research_repo_tools.release_staging import _read, receive_release_assets, staged_inventory
from research_repo_tools.release_validation import _GH_READ_DEADLINE, _python_package, _transient_read, api, distribution_names, parse_release_json
from research_repo_tools.release_workflow import _NATIVE, _configuration, _runner_value


def hosted_benchmark(settings: Config, args: argparse.Namespace) -> None:
    """Authenticate the current job against the staged benchmark dispatch."""
    # Include authentication of previous attempts in the same read budget.
    minutes = {"receive-benchmark": 300, "confirm-benchmark": 241}.get(args.operation)
    if minutes is None:
        _verify_benchmark_dispatch(settings, args)
        return
    deadline = time.monotonic() + minutes * 60
    if (outer := _GH_READ_DEADLINE.get()) is not None:
        deadline = min(deadline, outer)
    try:
        with _GH_READ_DEADLINE.set(deadline):
            _verify_benchmark_dispatch(settings, args)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
        if _transient_read(error) and "GITHUB_OUTPUT" in os.environ:
            with Path(os.environ["GITHUB_OUTPUT"]).open("ab") as stream:
                stream.write(b"transient_read=true\n")
        raise


def _verify_benchmark_dispatch(settings: Config, args: argparse.Namespace) -> None:
    started = time.monotonic()
    receive = args.operation == "receive-benchmark"
    confirm = args.operation == "confirm-benchmark"
    python = args.operation == "check-python-benchmark"
    repository = args.repository if receive or confirm or python else _settings(settings).repository
    if os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch" or os.environ.get("GITHUB_REPOSITORY") != repository:
        raise ValueError("expected the original benchmark dispatch attempt in the configured repository")
    event = _object(parse_release_json(_read(Path(_runner_value("GITHUB_EVENT_PATH")), 1024 * 1024)), "benchmark dispatch")
    inputs = _object(event.get("inputs"), "benchmark inputs", {"tag", "transfer", "digest"})
    if not isinstance(inputs["transfer"], str):
        raise ValueError("expected the serialized original benchmark transfer")
    transfer = inputs["transfer"].encode("utf-8")
    target = parse_release_target(deterministic_json(_object(parse_release_json(transfer), "benchmark transfer").get("target")))
    if (repository, inputs["tag"], os.environ.get("GITHUB_REF"), os.environ.get("GITHUB_SHA")) != (
        target.repository,
        target.tag,
        f"refs/tags/{target.tag}",
        target.commit,
    ) or target.expected_title != target.tag:
        raise ValueError("benchmark dispatch differs from the approved repository, tag or commit")
    transfer_digest = _digest(inputs["digest"], "benchmark dispatch digest")
    runner_attempt = _runner_value("GITHUB_RUN_ATTEMPT")
    if not python and runner_attempt != "1":
        from research_repo_tools.registry_dispatch import _benchmark_inputs, _benchmark_recovery, _runner_number

        workflow_ref = os.environ.get("GITHUB_WORKFLOW_REF", "")
        match = re.fullmatch(re.escape(f"{repository}/.github/workflows/") + r"([A-Za-z0-9_.-]+\.ya?ml)" + re.escape(f"@refs/tags/{target.tag}"), workflow_ref)
        if match is None:
            raise ValueError("expected the original benchmark dispatch attempt")
        if sha256(transfer) != transfer_digest:
            raise ValueError("staged batch differs from the trusted transfer")
        attempt = _runner_number("GITHUB_RUN_ATTEMPT")
        run, prior = _benchmark_recovery(target, match[1], _runner_number("GITHUB_RUN_ID"), _benchmark_inputs(target, transfer))
        if not prior or run["run_attempt"] != attempt:
            raise ValueError("recovery differs from the current benchmark dispatch attempt")
    if python:
        if (
            re.fullmatch(r"[1-9][0-9]*", args.preflight_attempt) is None
            or args.preflight_attempt != runner_attempt
            or parse_release_target(_read(args.target, 1024 * 1024)) != target
        ):
            raise ValueError("Python benchmark preflight attempt or captured draft differs from the dispatch")
        _python_package(args.package)
        archive = _render_asset_name(args.benchmark_asset, args.package, target.tag)
        inventory = staged_inventory(target, transfer, transfer_digest)
        if archive not in {name for name, _, _, _ in inventory}:
            raise ValueError("benchmark archive is missing from the staged transfer")
        with TemporaryDirectory(prefix="staged-python-benchmark-") as temporary:
            directory = Path(temporary).resolve() / "assets"
            receive_release_assets(settings.root, target, transfer, transfer_sha256=transfer_digest, output=directory, complete_inventory=True)
            _verify_staged_assets(directory, inventory, target, archive, args.package, crate=None)
            _require_reviewed_inventory(_observe_release_target(settings.root, target, checkout=None), inventory)
        print("Verified staged Python distributions and benchmark archive against the retained native acceptance.")
        return
    if receive or confirm:
        if confirm:
            inventory = staged_inventory(target, transfer, transfer_digest)
            _require_reviewed_inventory(_observe_release_target(settings.root, target, checkout=None), inventory)
            print(f"Confirmed {len(inventory)} staged assets on draft {target.release_id} at {target.commit}.")
        else:
            receive_release_assets(settings.root, target, transfer, transfer_sha256=transfer_digest, output=args.directory, complete_inventory=True)
        return

    inventory = staged_inventory(target, transfer, transfer_digest)
    config = _configuration(settings, commit=target.commit)
    if "benchmark-asset" not in config or os.environ.get("GITHUB_WORKFLOW_REF") != (
        f"{repository}/.github/workflows/{config['benchmark-workflow']}@refs/tags/{target.tag}"
    ):
        raise ValueError("benchmark verification requires the configured workflow at the released tag")
    native = _registry_evidence_policy(settings, _parse_evidence_policy(_native_policy_bytes(settings.root, config.get("native-policy", _NATIVE))))
    if native.guarantee == "python-distributions":
        kind = "python"
        crate = None
    elif native.guarantee == "cargo-archive" and native.signing_job is not None:
        kind = "cargo"
        crate = f"{native.package}-{target.tag[1:]}.crate"
    else:
        raise ValueError("staged benchmarks require native Python distributions or independently signed Cargo archive evidence")
    _checkout(settings.root, native.package, target.tag[1:], target.commit, path_in_vcs=native.path_in_vcs, package_kind=kind)
    archive = _render_asset_name(config["benchmark-asset"], native.package, target.tag)
    evidence, policy, accepted, crate_digest = _verify_staged_assets(args.directory, inventory, target, archive, native.package, crate=crate)
    binding = _object(_object(parse_release_json(accepted), "candidate acceptance")["binding"], "candidate binding")
    _verify_candidate_release(
        settings.root,
        evidence,
        policy,
        native,
        partial(api, repository=repository),
        acquisition_sha256=acquisition_assertion_digest(policy),
        publication_receipt=deterministic_json(binding["publication"]) if "publication" in binding else None,
        publication_sha256=_digest(binding["publication_sha256"], "publication digest") if "publication" in binding else None,
        expected=accepted,
        staged_crate_sha256=crate_digest,
        dependencies=settings.release.published_dependencies,
    )
    print(f"Verified retained acquisition, frozen acceptance and staged assets against the selected native CI evidence in {time.monotonic() - started:.2f}s.")


def _verify_staged_assets(
    directory: Path, inventory: frozenset[tuple[str, int, int, str]], target: ReleaseTarget, archive: str, package: str, *, crate: str | None
) -> tuple[Evidence, CandidatePolicy, bytes, str | None]:
    digests = {name: digest for name, _, _, digest in inventory}
    names = {archive, "policy.json", "acceptance.json"}
    if crate is not None and (len(names | {crate}) != 4 or names | {crate} != digests.keys() or {p.name for p in directory.iterdir()} != digests.keys()):
        raise ValueError("benchmark transfer requires the complete staged crate, archive, policy and acceptance")
    if len(names) != 3 or not names <= digests.keys() or {p.name for p in directory.iterdir()} != digests.keys():
        raise ValueError("staged benchmark archive, policy or acceptance differs from the full transfer inventory")
    records = {}
    for name, _, size, digest in inventory:
        data = _read(directory / name, size)
        if len(data) != size or sha256(data) != digest:
            raise ValueError(f"staged bytes differ from the reviewed transfer: {name}")
        if name in {"policy.json", "acceptance.json"}:
            records[name] = data
    policy = parse_candidate_policy(records["policy.json"])
    accepted = records["acceptance.json"]
    acceptance = _object(parse_release_json(accepted), "candidate acceptance")
    if crate is None:
        _match_python_distributions(acceptance, digests, target, archive, package)
    evidence = verify_candidate_archive(directory / archive, policy, accepted, target=target)
    if acceptance["archive_sha256"] != digests[archive]:
        raise ValueError("accepted archive differs from the reviewed transfer")
    return evidence, policy, accepted, digests[crate] if crate is not None else None


def _match_python_distributions(acceptance: dict[str, object], digests: dict[str, str], target: ReleaseTarget, archive: str, package: str) -> None:
    from research_repo_tools.release_evidence import SELECTION_SCHEMA

    native = _object(acceptance.get("native"), "native selection")
    native_policy = _object(native.get("policy"), "native policy")
    if (
        native.get("schema") != SELECTION_SCHEMA
        or native.get("package") != {"name": package, "version": target.tag[1:]}
        or (native_policy.get("repository"), native_policy.get("guarantee")) != (target.repository, "python-distributions")
        or _object(native.get("run"), "native run").get("head_sha") != target.commit
    ):
        raise ValueError("expected native Python distribution acceptance for the selected release")
    files = _object(native.get("files"), "accepted native distributions")
    names = distribution_names(target.tag, package=package, filenames=tuple(files))
    expected = {*names, archive, "policy.json", "acceptance.json"}
    if len(expected) != len(names) + 3 or expected != digests.keys():
        raise ValueError("expected exactly the accepted distributions, benchmark archive, policy and acceptance")
    if any(digests[name] != _digest(files[name], "accepted distribution digest") for name in names):
        raise ValueError("staged Python distribution differs from the accepted native distributions")
