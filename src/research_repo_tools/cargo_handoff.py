"""Freeze a CI-validated crate for a separate, checkout-free attestation job."""

import os
from contextlib import suppress
from functools import partial
from pathlib import Path

from research_repo_tools._dependency_observation import DependencyOperation
from research_repo_tools._git_checkout import _in_checkout
from research_repo_tools.ci import _check_command_file, export_environment
from research_repo_tools.config import Config
from research_repo_tools.dependency_provenance import PACKAGE, check_development_dependency
from research_repo_tools.evidence import sha256
from research_repo_tools.files import _directory_target, replace_many
from research_repo_tools.registry_dispatch import _tools
from research_repo_tools.release_evidence import MAX_CRATE_BYTES, create_evidence_manifest
from research_repo_tools.release_interfaces import _checkout, _native_policy_bytes, _parse_evidence_policy, _registry_evidence_policy
from research_repo_tools.release_metadata import read_package_info
from research_repo_tools.release_staging import _read
from research_repo_tools.release_validation import api, parse_release_json
from research_repo_tools.release_workflow import _NATIVE, _configuration


def prepare_cargo_handoff(settings: Config, directory: Path, output: Path, github_output: Path) -> None:
    """Bind the package from native CI to its exact main push and verified published supplier."""
    policy_path = _configuration(settings).get("native-policy", _NATIVE)
    policy_bytes = _native_policy_bytes(settings.root, policy_path)
    policy = _registry_evidence_policy(settings, _parse_evidence_policy(policy_bytes))
    if policy.guarantee != "cargo-archive" or policy.signing_job is None or policy.validation.branch != "main":
        raise ValueError("Cargo signing requires a signed archive policy for main")
    command_file = github_output.resolve()
    if any(_in_checkout(command_file, protected.resolve()) for protected in (settings.root, directory, output)) or (
        command_file.exists() and command_file.stat().st_nlink > 1
    ):
        raise ValueError("use a separate Actions output file outside the checkout, validated package and Cargo signing handoff")
    _check_command_file(github_output)
    development = check_development_dependency(settings.root)
    event = ("GITHUB_REPOSITORY", "GITHUB_EVENT_NAME", "GITHUB_REF", "GITHUB_WORKFLOW_REF")
    repo = policy.validation.repository
    branch = "refs/heads/main"
    if tuple(os.environ.get(key) for key in event) != (repo, "push", branch, f"{repo}/{policy.validation.workflow}@{branch}") or development is not None:
        export_environment(github_output, ("eligible",), environment={"eligible": "false"})
        print("CI package validated. Signing requires a published supplier on the configured main push.")
        return
    output = _directory_target(output)
    if _in_checkout(output, settings.root) or _in_checkout(output, directory.resolve()):
        raise ValueError("use a separate external Cargo signing handoff and Actions output file")
    dependencies = DependencyOperation(settings.root, (PACKAGE,))
    commit = os.environ["GITHUB_SHA"]
    version = read_package_info(settings.root / policy.path_in_vcs, kind="cargo", checkout=settings.root).version
    name = f"{policy.package}-{version}.crate"
    archive = directory / name
    _checkout(settings.root, policy.package, version, commit, path_in_vcs=policy.path_in_vcs, package_kind="cargo")
    manifest = create_evidence_manifest(
        policy,
        version,
        commit,
        int(os.environ["GITHUB_RUN_ID"]),
        int(os.environ["GITHUB_RUN_ATTEMPT"]),
        partial(api, repository=repo),
        archive=archive,
        tools=_tools(settings.root),
    )
    payload = _read(archive, MAX_CRATE_BYTES)
    if sha256(payload) != parse_release_json(manifest)["archive"]["sha256"]:
        raise ValueError("validated archive changed while preparing the signing handoff")
    files = {name: payload, "validation.json": manifest}

    def recheck() -> None:
        dependencies.verify()
        _checkout(settings.root, policy.package, version, commit, path_in_vcs=policy.path_in_vcs, package_kind="cargo")
        if _native_policy_bytes(settings.root, policy_path) != policy_bytes:
            raise ValueError("Cargo signing policy changed while preparing the handoff")

    try:
        output.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        if {path.name for path in output.iterdir()} != files.keys() or any(_read(output / path, len(data)) != data for path, data in files.items()):
            raise ValueError("existing Cargo signing handoff differs from the validated package") from None
        recheck()
    else:
        try:
            replace_many({output / path: data for path, data in files.items()}, verify=recheck)
        except BaseException:
            with suppress(OSError):
                output.rmdir()
            raise
    export_environment(github_output, ("eligible", "package"), environment={"eligible": "true", "package": name})
