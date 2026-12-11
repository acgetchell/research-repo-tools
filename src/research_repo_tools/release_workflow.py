"""Maintainer commands for staging and promoting one independently selected release."""

import argparse
import os
import re
import sys
import tomllib
from dataclasses import replace
from difflib import unified_diff
from pathlib import Path

lazy from research_repo_tools._console import console_text
lazy from research_repo_tools.config import Config
lazy from research_repo_tools.evidence import _digest, sha256
lazy from research_repo_tools.files import _publish_new_file
lazy from research_repo_tools.process import run_git_command
lazy from research_repo_tools.published_event import _render_asset_name
lazy from research_repo_tools.release_assets import ReleaseTarget, _read_target, _stable_tag, require_release_checkout, serialize_release_target
lazy from research_repo_tools.release_metadata import configured_metadata_policy, read_package_info
lazy from research_repo_tools.release_policy import relative_path
lazy from research_repo_tools.release_publishing import _settings, check_reviewed_release, publish_reviewed_transfer, verify_publication
lazy from research_repo_tools.release_staging import _read, receive_release_assets, review_digest, stage_release_assets, staged_inventory

__all__: list[str] = []

_NATIVE = "tooling/release-evidence.toml"
_RECEIPT = "tooling/draft-receipt.toml"
_WORKFLOW = "tooling/release-workflow.toml"
_WORKFLOW_LIMIT = 65536


def _runner_value(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise ValueError(f"release workflow requires {name}")
    return value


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


def _released_workflow_policy(root: Path, commit: str) -> bytes | None:
    from research_repo_tools.source_exports import _git

    # An empty successful listing proves absence. A missing commit or blob is an error.
    entry = _git(root, "ls-tree", "--full-tree", "--format=%(objectmode) %(objecttype) %(objectsize) %(objectname)", commit, "--", _WORKFLOW)
    if not entry:
        return None
    match = re.fullmatch(rb"100(?:644|755) blob ([0-9]+) ([0-9a-f]{40})\n", entry)
    if match is None or int(match[1]) > _WORKFLOW_LIMIT:
        raise ValueError("released workflow policy must be a regular file of at most 65536 bytes")
    return _git(root, "cat-file", "blob", match[2].decode("ascii"))


def _configuration(settings: Config, *, commit: str | None = None) -> dict[str, str]:
    if commit is None:
        path = settings.root / _WORKFLOW
        payload = _read(path, _WORKFLOW_LIMIT) if path.exists() else None
    else:
        payload = _released_workflow_policy(settings.root, commit)
    if payload is None:
        return {}
    raw = tomllib.loads(payload.decode("utf-8"))
    schema = raw.pop("schema", None)
    labels = {"benchmark-job", "benchmark-step"}
    paths = {"native-policy", "draft-receipt-policy", "benchmark-asset", "benchmark-workflow", "event-policy", "registry-workflow"}
    if type(schema) is not int or schema != 1 or raw.keys() - paths - labels:
        raise ValueError("unsupported release workflow configuration")
    if ("benchmark-asset" in raw) != ("benchmark-workflow" in raw):
        raise ValueError("configure benchmark-asset and benchmark-workflow together")
    options = {key: relative_path(raw[key]) for key in paths & raw.keys()}
    for key in labels & raw.keys():
        value = raw[key]
        if "benchmark-workflow" not in raw or not isinstance(value, str) or not value.strip() or not value.isprintable():
            raise ValueError(f"{key} must be a display name for a configured benchmark workflow")
        options[key] = value
    if "benchmark-workflow" in options and not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml", options["benchmark-workflow"]):
        raise ValueError("benchmark workflow must be a workflow filename")
    if "registry-workflow" in options and not re.fullmatch(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml", options["registry-workflow"]):
        raise ValueError("registry-workflow must identify a YAML file directly under .github/workflows")
    return options


def cargo_target(settings: Config) -> tuple[str, str]:
    """Select the Cargo manifest and package used by the signed registry workflow."""
    from research_repo_tools.release_interfaces import _native_policy_bytes, _parse_evidence_policy, _registry_evidence_policy
    from research_repo_tools.release_metadata import _read_toml, _require_table

    if _settings(settings).registry not in (None, "crates-io"):
        raise ValueError("a Cargo release target requires crates-io publishing")
    payload = _native_policy_bytes(settings.root, _configuration(settings).get("native-policy", _NATIVE))
    policy = _registry_evidence_policy(settings, _parse_evidence_policy(payload))
    if policy.guarantee != "cargo-archive":
        raise ValueError("a Cargo release target requires a Cargo archive evidence policy")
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


def _digest_file(path: Path) -> str:
    return _digest(_read(path, 66).decode("ascii").strip(), path.name)


def accept_benchmarks(settings: Config, tag: str, commit: str, selection: bytes, *, require_saved: bool) -> None:
    """Bind the configured original acquisition to the same selected native run."""
    config = _configuration(settings, commit=commit)
    if "benchmark-asset" not in config:
        return
    state = _state(settings, tag, commit)
    from research_repo_tools.release_backup import acquisition_directory

    owner = acquisition_directory(settings.root, _settings(settings).repository, tag)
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
    from research_repo_tools.release_backup import acquisition_directory

    owner = acquisition_directory(settings.root, _settings(settings).repository, tag)
    name = _render_asset_name(name, _settings(settings).package, tag)
    if name.casefold() in {"policy.json", "acceptance.json", "run.json", "evidence.json"}:
        raise ValueError("benchmark asset must be a distinct filename")
    for source in ("run.json", "evidence.json"):
        _retain(state / source, _read(owner / source, 256 << 20))
    # A public attachment name must never choose a path in the local handoff.
    archive = "benchmark.tar.gz"
    publish_publication(plan_candidate_archive(state, "run.json", "evidence.json", "policy.json", "acceptance.json", archive))
    return {name: _read(state / archive, 256 << 20), **{item: _read(state / item, 256 << 20) for item in ("policy.json", "acceptance.json")}}


def _verified_files(settings: Config, tag: str, state: Path, config: dict[str, str]) -> tuple[bytes, dict[str, bytes]]:
    """Revalidate the accepted native and benchmark files for this exact handoff."""
    from research_repo_tools.release_backup import accept_native_evidence

    files: dict[str, bytes] = {}
    directory, selection = accept_native_evidence(settings, Path(config.get("native-policy", _NATIVE)), require_saved=True, collect_files=files)
    if directory != state / "evidence":
        raise ValueError("accepted native evidence belongs to a different release handoff")
    if "benchmark-asset" in config:
        extra = _benchmark_files(settings, state, config["benchmark-asset"], tag)
        if extra.keys() & files.keys():
            raise ValueError("benchmark filename conflicts with a native release file")
        files.update(extra)
    return selection, files


def _collect(settings: Config, tag: str, commit: str, state: Path, recover_draft: tuple[int, int] | None = None) -> tuple[ReleaseTarget, dict[str, bytes]]:
    config = _configuration(settings, commit=commit)
    selection, files = _verified_files(settings, tag, state, config)
    if recover_draft is not None:
        from research_repo_tools.draft_workflow import recover_stage_target
        from research_repo_tools.release_interfaces import load_receipt_policy
        from research_repo_tools.release_receipts import TagSource

        target = recover_stage_target(
            settings,
            load_receipt_policy(settings.path(config.get("draft-receipt-policy", _RECEIPT))),
            TagSource(f"refs/tags/{tag}", commit),
            settings.path(config.get("native-policy", _NATIVE)),
            selection,
            *recover_draft,
            state / "draft",
        )
        return target, files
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


def _review_text(value: str, *, multiline: bool = False) -> str:
    """Keep release text readable without allowing control characters to alter terminal output."""
    if multiline:
        value = value.replace("\r\n", "\n")
    visible = "".join(c if c.isprintable() or (multiline and c in "\n\t") else ascii(c)[1:-1] for c in value)
    return console_text(visible, sys.stdout)


def _inspect(settings: Config, state: Path, target: ReleaseTarget) -> None:
    """Compare the captured draft with its staged assets, wording and changelog without recording approval."""
    from research_repo_tools.changelog import notes
    from research_repo_tools.release_assets import _observe_release_target

    transfer = _read(state / "transfer.json", 1024 * 1024)
    digest = sha256(transfer)
    expected = {name: (identifier, size, hashed) for name, identifier, size, hashed in staged_inventory(target, transfer, digest)}
    # Keep the captured ID, tag and commit checks. A title change should be visible in the report.
    release = _observe_release_target(settings.root, replace(target, expected_title=None), checkout=settings.root)
    print(f"{target.repository} draft {target.release_id}  {target.tag} at {target.commit}  draft={release.draft}")
    if release.html_url is None:
        raise ValueError("GitHub did not return a URL for the captured draft")
    body = release.body or ""
    print(f"{release.html_url}\nTitle: {_review_text(release.title or '')}\nRelease notes:\n{_review_text(body, multiline=True)}")
    entry, path, _ = notes(settings, target.tag)
    print(f"Changelog ({_review_text(path.name)}):\n{_review_text(entry, multiline=True)}")
    diff = "\n".join(unified_diff(entry.splitlines(), body.splitlines(), fromfile="changelog", tofile="draft", lineterm=""))
    if diff:
        print(_review_text(diff, multiline=True))
    elif entry != body:
        print("The changelog and draft differ only in line endings or their final newline.")
    observed = {name: (identifier, size, hashed) for name, identifier, size, hashed in release.assets}
    states = dict(release.asset_states)
    issues = []
    for name in sorted(expected.keys() | observed.keys()):
        wanted, actual = expected.get(name), observed.get(name)
        if actual is None:
            status = "missing"
        elif wanted is None:
            status = "extra"
        elif wanted != actual or states.get(actual[0]) != "uploaded":
            status = "changed"
        else:
            status = "matched"
        print(f"{status} {_review_text(name)}  expected (ID, bytes, SHA-256) {wanted}  live {actual}")
        if status != "matched":
            issues.append(_review_text(name))
    if issues:
        raise ValueError(f"draft inventory differs for {', '.join(issues)}")
    if review_digest(release, digest) != _digest_file(state / "staged-content.sha256"):
        raise ValueError("draft title or notes changed after staging")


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
        transfer_bytes = stage_release_assets(
            settings.root,
            target,
            paths,
            checkout=settings.root,
            dependencies=settings.release.published_dependencies,
            journal=state / "staging.json",
            destination=transfer,
            approve=True,
        )
        from research_repo_tools.release_assets import _observe_release_target, _require_reviewed_inventory

        release = _observe_release_target(settings.root, target, checkout=settings.root)
        digest = sha256(transfer_bytes)
        _require_reviewed_inventory(release, staged_inventory(target, transfer_bytes, digest))
        if release.html_url is None:
            raise ValueError("GitHub did not return a URL for the captured draft; rerun just release-stage")
        _retain(state / "staged-content.sha256", (review_digest(release, digest) + "\n").encode("ascii"))
        print(f"Draft {target.release_id}: {release.html_url}\nInspect with just release-inspect {target.tag}")
        return
    payload = _read(transfer, 1024 * 1024)
    digest = sha256(payload)
    expected = staged_inventory(target, payload, digest)
    if {(name, len(data), sha256(data)) for name, data in files.items()} != {(name, size, hashed) for name, _, size, hashed in expected}:
        raise ValueError("staged transfer differs from signed release files")
    release = check_reviewed_release(settings, target.tag, draft=True, target=target, reuse_evidence=reuse)
    from research_repo_tools.release_assets import _require_reviewed_inventory

    _require_reviewed_inventory(release, expected)
    wording = review_digest(release, digest)
    if wording != _digest_file(state / "staged-content.sha256"):
        raise ValueError("draft title or notes changed after staging")
    receive_release_assets(settings.root, target, payload, transfer_sha256=digest, output=state / "reviewed")
    from research_repo_tools.registry_dispatch import verify_benchmark

    verify_benchmark(settings, target, payload, record_review=True)
    _retain(state / "reviewed-ci.json", reuse if reuse is not None else b"null\n")
    _retain(state / "reviewed-content.sha256", (wording + "\n").encode("ascii"))
    _retain(state / "reviewed.sha256", (digest + "\n").encode("ascii"))
    print(f"Reviewed release {target.release_id}, transfer SHA-256 {digest}")
    for name, identifier, size, hashed in sorted(expected):
        print(f"{name}  {size} bytes  asset {identifier}  sha256:{hashed}")


def _published(settings: Config, target: ReleaseTarget, state: Path) -> dict[str, str]:
    from research_repo_tools.release_staging import verify_published_inventory

    transfer = _read(state / "transfer.json", 1024 * 1024)
    digest = _digest_file(state / "reviewed.sha256")
    verify_published_inventory(settings.root, target, transfer, transfer_sha256=digest)
    return {name: hashed for name, _, _, hashed in staged_inventory(target, transfer, digest)}


def _verify(settings: Config, target: ReleaseTarget, state: Path, *, attempts: int, interval: int) -> None:
    from research_repo_tools.registry import verify_published_distributions

    publishing = _settings(settings)
    hashes = _published(settings, target, state)
    verify_publication(settings, target.tag, target=target, require_crate_asset=publishing.registry == "crates-io", attempts=attempts, interval=interval)
    if publishing.registry == "pypi":
        template = _configuration(settings, commit=target.commit).get("benchmark-asset")
        benchmark = _render_asset_name(template, publishing.package, target.tag) if template is not None else None
        distributions = {name: digest for name, digest in hashes.items() if name.endswith((".whl", ".tar.gz")) and name != benchmark}
        verify_published_distributions(publishing.package, target.tag[1:], distributions)


def run_workflow(settings: Config, args: argparse.Namespace, *, prepared: tuple[ReleaseTarget, dict[str, bytes]] | None = None) -> None:
    """Carry the retained target and transfer through the maintainer's release actions."""
    from research_repo_tools import registry_dispatch
    from research_repo_tools.release_assets import _sha

    args = argparse.Namespace(**vars(args))
    for name in ("directory", "github_output", "output", "target", "target_dir"):
        if (path := getattr(args, name, None)) is not None:
            setattr(args, name, settings.path(str(path)))

    if args.operation in {"check-benchmark", "check-python-benchmark", "confirm-benchmark", "receive-benchmark"}:
        from research_repo_tools.staged_benchmark import hosted_benchmark

        hosted_benchmark(settings, args)
        return
    if args.operation in {"check-dispatch", "event-receipt"}:
        registry_dispatch.hosted(settings, args)
        return
    publishing = _settings(settings)
    metadata = configured_metadata_policy(settings)
    kind = metadata.package_kind if publishing.registry is None else "cargo" if publishing.registry == "crates-io" else "python"
    package = read_package_info(settings.root / metadata.package_path, kind=kind, checkout=settings.root)
    tag = _stable_tag(f"v{package.version}" if args.tag is None else args.tag)
    if tag != f"v{package.version}":
        raise ValueError("requested release tag differs from checkout package version")
    commit = _sha(run_git_command(["--no-pager", "rev-parse", "HEAD"], cwd=settings.root).stdout.strip())
    state = _state(settings, tag, commit)
    action = args.operation
    if action == "status":
        print(f"{tag} at {commit}\n{state}")
        for entry in (
            "evidence/acceptance.json",
            "draft/target.json",
            "staging.json",
            "transfer.json",
            "staged-content.sha256",
            "reviewed-ci.json",
            "reviewed-content.sha256",
            "reviewed.sha256",
            "dispatch.json",
        ):
            print(f"{'retained' if (state / entry).is_file() else 'missing '}  {entry}")
        return
    require_release_checkout(settings.root, commit)
    if action == "preflight":
        if "benchmark-asset" in _configuration(settings, commit=commit):
            from research_repo_tools.release_backup import acquisition_directory

            owner = acquisition_directory(settings.root, publishing.repository, tag)
            _run(
                settings,
                "evidence",
                "candidate-preflight",
                "--checkout",
                str(settings.root),
                "--commit",
                commit,
                "--policy",
                str(owner / "policy.json"),
                "--payload",
                str(owner / "run.json"),
                "--manifest",
                str(owner / "evidence.json"),
                "--publication-receipt",
                str(owner / "publication.json"),
                "--acquisition-sha256",
                _digest_file(owner / "acquisition.sha256"),
                "--publication-sha256",
                _digest_file(owner / "publication.sha256"),
            )
        return
    if action != "stage":
        required = ["draft/target.json", "transfer.json"]
        if action in {"benchmarks", "review", "inspect"}:
            required.append("staged-content.sha256")
        if action in {"publish", "recover-event", "upload", "verify"}:
            required.append("reviewed.sha256")
        if action == "publish" or (action == "verify" and publishing.registry is None):
            required.append("reviewed-content.sha256")
        for name in required:
            if not (state / name).exists():
                resume = (
                    "Staging is incomplete. Rerun just release-stage from the same checkout and handoff."
                    if not name.startswith("reviewed")
                    else f"Rerun just release-review {tag} after inspecting the draft."
                )
                raise ValueError(f"{tag}: missing {name}. {resume} See RECOVERING_RELEASES.md#recover-staging")
    if action == "publish" and publishing.registry is None:
        # The authenticated receipt was retained during review. Reuse that target
        # even when a lost PATCH response has already made the draft immutable.
        saved = _read_target(state / "draft/target.json")
        if (saved.repository, saved.tag, saved.commit) != (publishing.repository, tag, commit):
            raise ValueError("retained target differs from this release checkout")
        publish_reviewed_transfer(
            settings,
            saved,
            _read(state / "transfer.json", 1024 * 1024),
            transfer_sha256=_digest_file(state / "reviewed.sha256"),
            review_sha256=_digest_file(state / "reviewed-content.sha256"),
            reuse_evidence=_reviewed_ci(settings, state, args),
        )
        return
    if action in ("stage", "review", "publish"):
        target, files = prepared if prepared is not None else _collect(settings, tag, commit, state, args.recover_draft)
        if (target.repository, target.tag, target.commit) != (publishing.repository, tag, commit):
            raise ValueError("captured draft differs from this release")
        _retain(state / "draft" / "target.json", serialize_release_target(target))
        reuse = _reviewed_ci(settings, state, args) if action in {"review", "publish"} else None
        if action in ("stage", "review"):
            _stage_or_review(settings, action, state, target, files, reuse=reuse)
        else:
            digest = _digest_file(state / "reviewed.sha256")
            transfer = _read(state / "transfer.json", 1024 * 1024)
            assets = staged_inventory(target, transfer, digest)
            if {(name, len(data), sha256(data)) for name, data in files.items()} != {(name, size, hashed) for name, _, size, hashed in assets}:
                raise ValueError("original reviewed transfer and current verified candidate differ")
            from research_repo_tools.release_publishing import check_release_source

            if reuse is not None:
                # The packaged release-event and dispatch jobs require every check on the release commit.
                check_release_source(settings, tag, commit=target.commit)
            registry_dispatch.check_upload_capacity(settings, target, state, transfer)
            publish_reviewed_transfer(
                settings, target, transfer, transfer_sha256=digest, review_sha256=_digest_file(state / "reviewed-content.sha256"), reuse_evidence=reuse
            )
        return
    target = _read_target(state / "draft" / "target.json")
    if (target.repository, target.tag, target.commit) != (publishing.repository, tag, commit):
        raise ValueError("retained target differs from this release checkout")
    if action == "inspect":
        _inspect(settings, state, target)
    elif action == "verify" and publishing.registry is None:
        from research_repo_tools.release_staging import verify_published_inventory

        transfer = _read(state / "transfer.json", 1024 * 1024)
        digest = _digest_file(state / "reviewed.sha256")
        published = verify_published_inventory(settings.root, target, transfer, transfer_sha256=digest)
        if review_digest(published, digest) != _digest_file(state / "reviewed-content.sha256"):
            raise ValueError("published title or notes differ from the original review")
        print(f"Verified immutable GitHub release {target.tag} ({target.release_id})")
    elif action == "verify":
        _verify(settings, target, state, attempts=args.attempts, interval=args.interval)
    elif action == "benchmarks":
        registry_dispatch.benchmarks(
            settings, target, state, _configuration(settings, commit=target.commit), recover_run=args.recover_run, resume_fetch=args.resume_fetch
        )
    elif action == "recover-event":
        registry_dispatch.recover_event(settings, target, state, run=args.run_id, target_dir=args.target_dir)
    elif action == "upload":
        registry_dispatch.upload(settings, target, state, failed_run=args.failed_run)


def _positive_id(value: str) -> int:
    try:
        identifier = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive GitHub ID") from None
    if identifier < 1:
        raise argparse.ArgumentTypeError("expected a positive GitHub ID")
    return identifier


def add_commands(release) -> None:
    """Register the maintainer workflow operations under the release command group."""
    commands = release.add_parser("workflow", help="stage, review and promote the retained exact-commit release").add_subparsers(
        dest="operation", required=True
    )
    for action in (
        "benchmarks",
        "check-benchmark",
        "check-dispatch",
        "check-python-benchmark",
        "confirm-benchmark",
        "event-receipt",
        "inspect",
        "preflight",
        "publish",
        "receive-benchmark",
        "recover-event",
        "review",
        "stage",
        "status",
        "upload",
        "verify",
    ):
        command = commands.add_parser(action)
        if action == "check-python-benchmark":
            command.description = "Verify a complete staged Python benchmark transfer from the dispatch and the independently captured draft."
            command.add_argument("--benchmark-asset", required=True, help="consumer benchmark archive name or template")
            command.add_argument("--package", required=True, help="Python package named in the native release evidence")
            command.add_argument("--preflight-attempt", required=True, help="run attempt from the successful draft preflight job")
            command.add_argument("--repository", required=True, help="owner/repository authorized by the dispatch workflow")
            command.add_argument("--target", type=Path, required=True, help="draft target JSON captured by preflight")
            continue
        if action in {"check-benchmark", "confirm-benchmark", "receive-benchmark"}:
            if action != "confirm-benchmark":
                command.add_argument("--directory", type=Path, required=True, help="external directory for the original inert staged batch")
            if action != "check-benchmark":
                command.add_argument("--repository", required=True, help="repository authorized by the trusted dispatch workflow")
            continue
        if action in {"check-dispatch", "event-receipt"}:
            command.add_argument(
                "--output",
                type=Path,
                required=action == "event-receipt",
                help="published-event receipt file" if action == "event-receipt" else "directory for verified Python distributions; existing files must match",
            )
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
        command.add_argument("tag", nargs="?" if action in {"preflight", "stage", "status"} else None)
        if action == "recover-event":
            command.add_argument("--run-id", type=_positive_id, required=True, help="original failed published event run")
            command.add_argument("--target-dir", type=Path, required=True, help="Cargo target directory containing the exact reproduced archive")
        if action in {"stage", "review", "publish"}:
            command.add_argument(
                "--recover-draft",
                nargs=2,
                type=_positive_id,
                metavar=("RUN", "RELEASE"),
                help="authenticate the failed original writer and independently confirmed release ID",
            )
        if action == "benchmarks":
            recovery = command.add_mutually_exclusive_group()
            recovery.add_argument("--recover-run", type=_positive_id, metavar="RUN_ID", help="restore a missing receipt from the original benchmark run")
            recovery.add_argument(
                "--resume-fetch", type=_positive_id, metavar="RUN_ID", help="rerun the original benchmark workflow after a proven transient draft read failure"
            )
        if action in {"publish", "stage", "upload"}:
            command.add_argument("--approve", action="store_true", required=True)
        if action in {"review", "publish"}:
            command.add_argument(
                "--reuse-evidence", type=Path, default=os.environ.get("RRT_RELEASE_REUSE_EVIDENCE"), help="original CI reuse approval for this draft"
            )
        if action == "upload":
            command.add_argument("failed_run", type=_positive_id, nargs="?", help="latest failed dispatch whose verification failed before upload")
        if action == "verify":
            command.add_argument("--attempts", type=int, default=7)
            command.add_argument("--interval", type=int, default=10)
