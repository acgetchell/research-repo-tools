"""Verify the original hosted benchmark dispatch and retained staged acquisition."""

import argparse
import os
import time
from functools import partial
from pathlib import Path

from research_repo_tools.candidate_reuse import _verify_candidate_release, acquisition_assertion_digest, parse_candidate_policy, verify_candidate_archive
from research_repo_tools.config import Config
from research_repo_tools.evidence import _digest, _object, deterministic_json, sha256
from research_repo_tools.published_event import _render_asset_name
from research_repo_tools.release_assets import parse_release_target
from research_repo_tools.release_interfaces import _checkout, _native_policy_bytes, _parse_evidence_policy, _registry_evidence_policy
from research_repo_tools.release_publishing import _settings
from research_repo_tools.release_staging import _read, _reviewed_inventory, receive_release_assets
from research_repo_tools.release_validation import api, parse_release_json
from research_repo_tools.release_workflow import _NATIVE, _configuration


def hosted_benchmark(settings: Config, args: argparse.Namespace) -> None:
    """Read dispatch inputs directly from Actions in both jobs of the original attempt."""
    started = time.monotonic()
    receive = args.operation == "receive-benchmark"
    repository = args.repository if receive else _settings(settings).repository
    if (
        os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or os.environ.get("GITHUB_RUN_ATTEMPT") != "1"
        or os.environ.get("GITHUB_REPOSITORY") != repository
    ):
        raise ValueError("expected the original benchmark dispatch attempt in the configured repository")
    event = _object(parse_release_json(_read(Path(os.environ["GITHUB_EVENT_PATH"]), 1024 * 1024)), "benchmark dispatch")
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
    directory = args.directory
    if receive:
        receive_release_assets(settings.root, target, transfer, transfer_sha256=transfer_digest, output=directory, complete_inventory=True)
        return

    inventory = _reviewed_inventory(target, transfer, transfer_digest)
    config = _configuration(settings, commit=target.commit)
    if "benchmark-asset" not in config or os.environ.get("GITHUB_WORKFLOW_REF") != (
        f"{repository}/.github/workflows/{config['benchmark-workflow']}@refs/tags/{target.tag}"
    ):
        raise ValueError("benchmark verification requires the configured workflow at the released tag")
    native = _registry_evidence_policy(settings, _parse_evidence_policy(_native_policy_bytes(settings.root, config.get("native-policy", _NATIVE))))
    if native.guarantee != "cargo-archive" or native.signing_job is None:
        raise ValueError("staged benchmarks require independently signed Cargo archive evidence")
    _checkout(settings.root, native.package, target.tag[1:], target.commit, path_in_vcs=native.path_in_vcs, package_kind="cargo")
    archive = _render_asset_name(config["benchmark-asset"], native.package, target.tag)
    crate = f"{native.package}-{target.tag[1:]}.crate"
    names = {archive, crate, "acceptance.json", "policy.json"}
    if len(names) != 4 or {name for name, _, _, _ in inventory} != names or {p.name for p in directory.iterdir()} != names:
        raise ValueError("benchmark transfer requires the complete staged crate, archive, policy and acceptance")
    records = {}
    digests = {}
    for name, _, size, digest in inventory:
        data = _read(directory / name, size)
        if len(data) != size or sha256(data) != digest:
            raise ValueError(f"staged bytes differ from the reviewed transfer: {name}")
        digests[name] = digest
        if name in {"policy.json", "acceptance.json"}:
            records[name] = data
    policy = parse_candidate_policy(records["policy.json"])
    accepted = records["acceptance.json"]
    evidence = verify_candidate_archive(directory / archive, policy, accepted, target=target)
    acceptance = _object(parse_release_json(accepted), "candidate acceptance")
    if acceptance["archive_sha256"] != digests[archive]:
        raise ValueError("accepted archive differs from the reviewed transfer")
    binding = _object(acceptance["binding"], "candidate binding")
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
        staged_crate_sha256=digests[crate],
        dependencies=settings.release.published_dependencies,
    )
    print(f"Verified retained acquisition, frozen acceptance and staged crate against signed CI bytes in {time.monotonic() - started:.2f}s.")
