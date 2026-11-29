"""Maintainer commands for staging and promoting one independently selected release."""

import argparse
import os
import tomllib
from pathlib import Path

lazy from research_repo_tools.config import Config
lazy from research_repo_tools.evidence import _digest, sha256
lazy from research_repo_tools.files import _publish_new_file
lazy from research_repo_tools.process import run_git_command
lazy from research_repo_tools.published_event import _render_asset_name
lazy from research_repo_tools.release_assets import ReleaseTarget, _read_target, _stable_tag, require_release_checkout, serialize_release_target
lazy from research_repo_tools.release_metadata import configured_metadata_policy, read_package_info
lazy from research_repo_tools.release_policy import relative_path
lazy from research_repo_tools.release_publishing import _settings, check_reviewed_release, publish_reviewed_release, verify_publication
lazy from research_repo_tools.release_staging import _read, _reviewed_inventory, receive_release_assets, stage_release_assets

__all__: list[str] = []

_NATIVE = "tooling/release-evidence.toml"
_RECEIPT = "tooling/draft-receipt.toml"


def _run(settings: Config, *arguments: str) -> None:
    from research_repo_tools import cli

    args = cli.parser().parse_args(["release", *arguments])
    if cli.run(args, settings):
        raise ValueError(f"release {' '.join(arguments[:2])} failed; retain the original handoff")


def _retain(path: Path, payload: bytes) -> None:
    try:
        _publish_new_file(path, payload)
    except FileExistsError:
        if _read(path, len(payload)) != payload:
            raise ValueError(f"original release handoff differs at {path}") from None


def _configuration(settings: Config) -> dict[str, str]:
    path = settings.root / "tooling/release-workflow.toml"
    if not path.exists():
        return {}
    raw = tomllib.loads(_read(path, 65536).decode("utf-8"))
    schema = raw.pop("schema", None)
    if (
        type(schema) is not int
        or schema != 1
        or raw.keys() - {"native-policy", "draft-receipt-policy", "benchmark-asset", "benchmark-workflow", "event-policy"}
    ):
        raise ValueError("unsupported release workflow configuration")
    if ("benchmark-asset" in raw) != ("benchmark-workflow" in raw):
        raise ValueError("configure benchmark-asset and benchmark-workflow together")
    return {key: relative_path(value) for key, value in raw.items()}


def cargo_target(settings: Config) -> tuple[str, str]:
    """Select the Cargo manifest and package used by the signed registry workflow."""
    from research_repo_tools.release_interfaces import _native_policy_bytes, _parse_evidence_policy, _registry_evidence_policy
    from research_repo_tools.release_metadata import _read_toml, _require_table

    if _settings(settings).registry != "crates-io":
        raise ValueError("a Cargo release target requires crates-io publishing")
    payload = _native_policy_bytes(settings.root, _configuration(settings).get("native-policy", _NATIVE))
    policy = _registry_evidence_policy(settings, _parse_evidence_policy(payload))
    relative = relative_path((Path(policy.path_in_vcs) / "Cargo.toml").as_posix())
    manifest = settings.root.resolve() / relative
    if not manifest.is_file() or manifest.resolve() != manifest:
        raise ValueError(f"expected a regular Cargo manifest in the checkout at {relative}")
    if _require_table(_read_toml(manifest), "package", manifest).get("name") != policy.package:
        raise ValueError(f"{relative} must declare the configured Cargo package {policy.package}")
    return f"./{relative}", policy.package


def cargo_fetch(settings: Config) -> int:
    """Populate the managed Cargo cache for the release crate and every declared Cargo graph."""
    from research_repo_tools import toolchain, toolchain_config
    from research_repo_tools.dependency_policy import load_policy
    from research_repo_tools.release_metadata import _cargo_workspace, _checked_metadata_file

    selected, _ = cargo_target(settings)
    checkout = settings.root.resolve()
    workspace, _ = _cargo_workspace((checkout / selected).parent, checkout=checkout)
    roots = {workspace / "Cargo.toml"}
    policy = load_policy(checkout)
    if policy is not None:
        roots.update(
            _checked_metadata_file(checkout / project.directory / "Cargo.toml", checkout) for project in policy.projects if project.ecosystem == "cargo"
        )
    runtime = toolchain.Runtime(toolchain_config.load(settings), tools=("cargo",))
    for manifest in sorted(roots):
        result = toolchain.run_command(runtime, ["cargo", "fetch", "--locked", "--manifest-path", str(manifest)])
        if result:
            return result
    return 0


def _state(settings: Config, tag: str, commit: str) -> Path:
    from research_repo_tools.release_backup import evidence_directory

    return evidence_directory(settings.root, _settings(settings).repository, tag, commit).parent


def _owner(state: Path) -> Path:
    path = Path(os.environ.get("RRT_RELEASE_ACQUISITION", state.parent / "acquisition"))
    if not path.is_absolute():
        raise ValueError("RRT_RELEASE_ACQUISITION must identify the original absolute acquisition directory")
    return path


def _digest_file(path: Path) -> str:
    return _digest(_read(path, 66).decode("ascii").strip(), path.name)


def accept_benchmarks(settings: Config, tag: str, commit: str, selection: bytes, *, require_saved: bool) -> None:
    """Bind the configured original acquisition to the same selected native run."""
    config = _configuration(settings)
    if "benchmark-asset" not in config:
        return
    state = _state(settings, tag, commit)
    owner = _owner(state)
    accepted = state / "acceptance.json"
    original = accepted.exists()
    if require_saved and not original:
        raise ValueError("accept the benchmark acquisition with release-evidence before tagging")
    # The existing candidate verifier guards the native selection, required hosted
    # checks and original acquisition digests throughout its grouped file update.
    _run(
        settings,
        "evidence",
        "candidate",
        config.get("native-policy", _NATIVE),
        "--required-checks",
        "--checkout",
        str(settings.root),
        "--commit",
        commit,
        "--policy",
        str(owner / "policy.json"),
        "--policy-output",
        str(state / "policy.json"),
        "--payload",
        str(owner / "run.json"),
        "--manifest",
        str(owner / "evidence.json"),
        "--acquisition-sha256",
        _digest_file(owner / "acquisition.sha256"),
        "--publication-receipt",
        str(owner / "publication.json"),
        "--publication-sha256",
        _digest_file(owner / "publication.sha256"),
        "--native-output",
        str(state / "evidence" / "selection.json"),
        "--output",
        str(state / ("revalidated.json" if original else "acceptance.json")),
        *(("--acceptance", str(accepted)) if original else ()),
        "--format",
        "summary",
    )
    if _read(state / "evidence" / "selection.json", len(selection)) != selection:
        raise ValueError("benchmark acceptance and saved native selection differ")


def _benchmark_files(settings: Config, state: Path, name: str, tag: str) -> dict[str, bytes]:
    from research_repo_tools.candidate_reuse import plan_candidate_archive
    from research_repo_tools.publication import publish_publication

    owner = _owner(state)
    name = _render_asset_name(name, _settings(settings).package, tag)
    if name.casefold() in {"policy.json", "acceptance.json", "run.json", "evidence.json"}:
        raise ValueError("benchmark asset must be a distinct filename")
    for source in ("run.json", "evidence.json"):
        _retain(state / source, _read(owner / source, 256 << 20))
    # A public attachment name must never choose a path in the local handoff.
    archive = "benchmark.tar.gz"
    publish_publication(plan_candidate_archive(state, "run.json", "evidence.json", "policy.json", "acceptance.json", archive))
    return {name: _read(state / archive, 256 << 20), **{item: _read(state / item, 256 << 20) for item in ("policy.json", "acceptance.json")}}


def _collect(settings: Config, tag: str, commit: str, state: Path) -> tuple[ReleaseTarget, dict[str, bytes]]:
    from research_repo_tools.release_backup import accept_native_evidence

    config = _configuration(settings)
    files: dict[str, bytes] = {}
    _, selection = accept_native_evidence(settings, Path(config.get("native-policy", _NATIVE)), require_saved=True, collect_files=files)
    _run(
        settings,
        "assets",
        "retrieve",
        config.get("draft-receipt-policy", _RECEIPT),
        "--tag",
        tag,
        "--commit",
        commit,
        "--expected-native-sha256",
        sha256(selection),
        "--output",
        str(state / "draft"),
    )
    target = _read_target(state / "draft" / "target.json")
    if "benchmark-asset" in config:
        extra = _benchmark_files(settings, state, config["benchmark-asset"], tag)
        if extra.keys() & files.keys():
            raise ValueError("benchmark filename conflicts with a native release file")
        files.update(extra)
    return target, files


def _reviewed_ci(settings: Config, state: Path, args: argparse.Namespace) -> bytes | None:
    """Use the CI decision retained during draft review on every publication pass."""
    from research_repo_tools.cli import _reuse_payload

    selected = _reuse_payload(args, settings)
    path = state / "reviewed-ci.json"
    if args.operation == "review" and not path.exists():
        return selected
    record = _read(path, 1024 * 1024)
    original = None if record == b"null\n" else record
    if selected is not None and selected != original:
        raise ValueError("CI reuse approval differs from the selection used for draft review")
    return original


def _stage_or_review(settings: Config, action: str, state: Path, target: ReleaseTarget, files: dict[str, bytes], *, reuse: bytes | None = None) -> None:
    transfer = state / "transfer.json"
    if action == "stage":
        paths = []
        for name, payload in files.items():
            if relative_path(name) != Path(name).name:
                raise ValueError("release assets must be filenames")
            path = state / "package" / name
            _retain(path, payload)
            paths.append(path)
        stage_release_assets(
            settings.root,
            target,
            paths,
            checkout=settings.root,
            dependencies=settings.release.published_dependencies,
            journal=state / "staging.json",
            destination=transfer,
            approve=True,
        )
        return
    payload = _read(transfer, 1024 * 1024)
    digest = sha256(payload)
    expected = _reviewed_inventory(target, payload, digest)
    if {(name, len(data), sha256(data)) for name, data in files.items()} != {(name, size, hashed) for name, _, size, hashed in expected}:
        raise ValueError("staged transfer differs from signed release files")
    release = check_reviewed_release(settings, target.tag, draft=True, target=target, reuse_evidence=reuse)
    from research_repo_tools.release_assets import _require_reviewed_inventory

    _require_reviewed_inventory(release, expected)
    receive_release_assets(settings.root, target, payload, transfer_sha256=digest, output=state / "reviewed")
    _retain(state / "reviewed-ci.json", reuse if reuse is not None else b"null\n")
    _retain(state / "reviewed.sha256", (digest + "\n").encode("ascii"))
    print(f"Reviewed release {target.release_id}, transfer SHA-256 {digest}")
    for name, identifier, size, hashed in sorted(expected):
        print(f"{name}  {size} bytes  asset {identifier}  sha256:{hashed}")


def _published(settings: Config, target: ReleaseTarget, state: Path) -> dict[str, str]:
    from research_repo_tools.release_staging import verify_published_inventory

    transfer = _read(state / "transfer.json", 1024 * 1024)
    digest = _digest_file(state / "reviewed.sha256")
    verify_published_inventory(settings.root, target, transfer, transfer_sha256=digest)
    return {name: hashed for name, _, _, hashed in _reviewed_inventory(target, transfer, digest)}


def _verify(settings: Config, target: ReleaseTarget, state: Path, *, attempts: int, interval: int) -> None:
    from research_repo_tools.registry import verify_published_distributions

    publishing = _settings(settings)
    hashes = _published(settings, target, state)
    verify_publication(settings, target.tag, target=target, require_crate_asset=publishing.registry == "crates-io", attempts=attempts, interval=interval)
    if publishing.registry == "pypi":
        template = _configuration(settings).get("benchmark-asset")
        benchmark = _render_asset_name(template, publishing.package, target.tag) if template is not None else None
        distributions = {name: digest for name, digest in hashes.items() if name.endswith((".whl", ".tar.gz")) and name != benchmark}
        verify_published_distributions(publishing.package, target.tag[1:], distributions)


def run_workflow(settings: Config, args: argparse.Namespace, *, prepared: tuple[ReleaseTarget, dict[str, bytes]] | None = None) -> None:
    """Carry the retained target and transfer through the maintainer's release actions."""
    from research_repo_tools import registry_dispatch
    from research_repo_tools.release_assets import _sha

    if args.operation in {"check-dispatch", "event-receipt"}:
        registry_dispatch.hosted(settings, args)
        return
    publishing = _settings(settings)
    package_root = settings.root / configured_metadata_policy(settings).package_path
    package = read_package_info(package_root, kind="cargo" if publishing.registry == "crates-io" else "python", checkout=settings.root)
    tag = _stable_tag(f"v{package.version}" if args.tag is None else args.tag)
    if tag != f"v{package.version}":
        raise ValueError("requested release tag differs from checkout package version")
    commit = _sha(run_git_command(["--no-pager", "rev-parse", "HEAD"], cwd=settings.root).stdout.strip())
    state = _state(settings, tag, commit)
    action = args.operation
    if action == "status":
        print(f"{tag} at {commit}\n{state}")
        for entry in ("evidence/acceptance.json", "draft/target.json", "staging.json", "transfer.json", "reviewed.sha256", "dispatch.json"):
            print(f"{'retained' if (state / entry).is_file() else 'missing '}  {entry}")
        return
    require_release_checkout(settings.root, commit)
    if action in ("stage", "review", "publish"):
        target, files = prepared if prepared is not None else _collect(settings, tag, commit, state)
        if (target.repository, target.tag, target.commit) != (publishing.repository, tag, commit):
            raise ValueError("captured draft differs from this release")
        _retain(state / "draft" / "target.json", serialize_release_target(target))
        reuse = _reviewed_ci(settings, state, args) if action in {"review", "publish"} else None
        if action in ("stage", "review"):
            _stage_or_review(settings, action, state, target, files, reuse=reuse)
        else:
            digest = _digest_file(state / "reviewed.sha256")
            transfer = _read(state / "transfer.json", 1024 * 1024)
            assets = _reviewed_inventory(target, transfer, digest)
            if {(name, len(data), sha256(data)) for name, data in files.items()} != {(name, size, hashed) for name, _, size, hashed in assets}:
                raise ValueError("original reviewed transfer and current verified candidate differ")
            from dataclasses import replace

            from research_repo_tools.release_publishing import _require_immutable_releases, check_release_source

            if reuse is not None:
                # The packaged release-event and dispatch jobs require every check on the release commit.
                check_release_source(settings, tag, commit=target.commit)
            registry_dispatch.check_upload_capacity(settings, tag, state, transfer)
            _require_immutable_releases(settings.root, target.repository)
            staged_settings = replace(settings, publishing=replace(publishing, require_immutable=True))
            publish_reviewed_release(staged_settings, tag, target=target, expected_assets=assets, reuse_evidence=reuse)
        return
    target = _read_target(state / "draft" / "target.json")
    if (target.repository, target.tag, target.commit) != (publishing.repository, tag, commit):
        raise ValueError("retained target differs from this release checkout")
    if action == "verify":
        _verify(settings, target, state, attempts=args.attempts, interval=args.interval)
    elif action == "benchmarks":
        registry_dispatch.benchmarks(settings, target, state, _configuration(settings), recover_run=args.recover_run)
    elif action == "upload":
        registry_dispatch.upload(settings, target, state, failed_run=args.failed_run)


def add_commands(release) -> None:
    commands = release.add_parser("workflow", help="stage, review and promote the retained exact-commit release").add_subparsers(
        dest="operation", required=True
    )
    for action in ("benchmarks", "check-dispatch", "event-receipt", "publish", "review", "stage", "status", "upload", "verify"):
        command = commands.add_parser(action)
        if action in {"check-dispatch", "event-receipt"}:
            command.add_argument("--output", type=Path, required=action == "event-receipt")
            if action == "check-dispatch":
                command.add_argument(
                    "--github-output", type=Path, help="export the authenticated release ID, event run ID and attempt for the approved Python upload"
                )
                command.add_argument(
                    "--print-upload-deadline",
                    action="store_true",
                    help="print the final eligible Unix microsecond from a verified python-distributions freshness policy",
                )
            command.add_argument("--target-dir", type=Path)
            continue
        command.add_argument("tag", nargs="?" if action in {"stage", "status"} else None)
        if action == "benchmarks":
            command.add_argument("--recover-run", type=int, help="restore a missing local receipt from the original benchmark run's retained input record")
        if action in {"publish", "stage", "upload"}:
            command.add_argument("--approve", action="store_true", required=True)
        if action in {"review", "publish"}:
            command.add_argument(
                "--reuse-evidence", type=Path, default=os.environ.get("RRT_RELEASE_REUSE_EVIDENCE"), help="original CI reuse approval for this draft"
            )
        if action == "upload":
            command.add_argument("failed_run", type=int, nargs="?", help="latest failed dispatch whose verification failed before upload")
        if action == "verify":
            command.add_argument("--attempts", type=int, default=7)
            command.add_argument("--interval", type=int, default=10)
