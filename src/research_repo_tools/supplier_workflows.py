"""Reconcile explicitly selected supplier workflow pins with a published RRT release."""

import sys
import tempfile
import tomllib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

from packaging.version import Version
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from research_repo_tools import (
    _python_probe,
    action_updates,
    config,
    dependency_sources,
    files,
    python_promotion,
    release_credentials,
    toolchain_config,
    workflow_uses,
)
from research_repo_tools._console import console_text
from research_repo_tools._git_checkout import _in_checkout
from research_repo_tools._supplier_yaml import REPOSITORY, targets
from research_repo_tools.dependency_policy import POLICY_FILE, InputSnapshot
from research_repo_tools.dependency_provenance import _requirements, _source
from research_repo_tools.dependency_sources import GitCommit, RegistryRelease, SourceProvider
from research_repo_tools.dependency_workflows import SourcePlan
from research_repo_tools.evidence import deterministic_json, sha256
from research_repo_tools.process import resolve_executable, run_command
from research_repo_tools.python_baseline import PACKAGE
from research_repo_tools.release_validation import distribution_names
from research_repo_tools.tool_pins import check_uv


def _release_commit(provider: SourceProvider, version: str, names: set[str]) -> str:
    tag = f"v{version}"

    def lookup(endpoint: str) -> dict[str, object]:
        return python_promotion._lookup(provider, f"https://api.github.com/{endpoint}")

    release = lookup(f"repos/{REPOSITORY}/releases/tags/{tag}")
    if release.get("tag_name") != tag or release.get("draft") is not False or release.get("prerelease") is not False:
        raise ValueError(f"expected a published stable {REPOSITORY} release for {tag}")
    commit = action_updates.resolve_tag(REPOSITORY, tag, lookup)
    source = GitCommit("python", PACKAGE, REPOSITORY, commit)
    if dependency_sources.verify_source(source, provider=provider).version != version:
        raise ValueError(f"{tag}: release commit does not supply {PACKAGE}=={version}")
    for name in sorted(names):
        path = f".github/workflows/{name}"
        payload = provider.read(f"https://raw.githubusercontent.com/{REPOSITORY}/{commit}/{path}")
        document = workflow_uses._document(Path(path), payload.decode("utf-8"))
        event = document.get("on")
        if event is None or not _declares_workflow_call(event, Path(path)):
            raise ValueError(f"{tag}: {path} does not declare workflow_call")
    return commit


def _declares_workflow_call(event: Node, path: Path) -> bool:
    if isinstance(event, MappingNode):
        return "workflow_call" in workflow_uses._mapping(event, path)
    events = event.value if isinstance(event, SequenceNode) else [event]
    return any(isinstance(node, ScalarNode) and node.value == "workflow_call" for node in events)


def _cutoff(uploads: tuple[dict[str, object], ...]) -> str:
    """Select the first whole UTC second strictly after every release upload."""
    timestamps = []
    try:
        for upload in uploads:
            value = upload.get("upload_time_iso_8601")
            if not isinstance(value, str) or (timestamp := datetime.fromisoformat(value)).tzinfo is None:
                raise ValueError("missing timezone-aware timestamp")
            timestamps.append(timestamp.astimezone(UTC))
        cutoff = max(timestamps).replace(microsecond=0) + timedelta(seconds=1)
    except (OverflowError, ValueError) as error:
        raise ValueError("PyPI upload_time_iso_8601 must give a timezone-aware timestamp with a representable UTC cutoff") from error
    return cutoff.isoformat().replace("+00:00", "Z")


def _probe(root: Path, uv_version: str, version: str, cutoff: str, python: str | None) -> None:
    """Resolve with the pinned uv in a clean directory. Never execute workflow or checkout code."""
    environment = {
        key: value
        for key, value in release_credentials.environment(python_promotion._external_environment(root)).items()
        if not key.upper().startswith(("UV_", "PYTHON", "PIP_"))
        and key.upper() not in {"VIRTUAL_ENV", "CONDA_PREFIX", "RRT_GITHUB_LOOKUP_TOKEN", "__PYVENV_LAUNCHER__"}
    }
    with tempfile.TemporaryDirectory(prefix="supplier-probe-") as directory:
        cwd = Path(directory).resolve()
        uv = resolve_executable("uv", cwd=cwd, env=environment)
        if _in_checkout(uv, root) or _in_checkout(cwd, root):
            raise ValueError("isolated supplier probe requires uv and a temporary directory outside the checkout")
        if check_uv(output=run_command(uv, ["--version"], cwd=cwd, env=environment, timeout=30).stdout) != uv_version:
            raise ValueError(f"isolated supplier probe requires uv {uv_version}")
        args = ["tool", "run", "--no-config", "--isolated", "--managed-python"]
        if python is not None:
            args += ["--python", python]
        args += ["--exclude-newer", cutoff, "--from", f"{PACKAGE}=={version}", "python"]
        result = run_command(uv, [*args, *_python_probe.command("distribution", PACKAGE)], cwd=cwd, env=environment, timeout=300)
        if result.stdout.strip() != version:
            raise ValueError(f"isolated runner did not resolve {PACKAGE}=={version} from PyPI")


def paths(settings: config.Config) -> tuple[str, ...]:
    """List the exact regular workflow files covered by the declaration."""
    names = tuple(dict.fromkeys(item.path for item in settings.toolchain.supplier_workflows))
    for name in names:
        path = settings.root / name
        if not files._regular_or_missing(path) or not path.is_file():
            raise ValueError(f"{name}: expected a regular supplier workflow without links")
        parent = settings.root
        for part in Path(name).parts:
            if not any(entry.name == part for entry in parent.iterdir()):
                raise ValueError(f"{name}: supplier workflow spelling differs from the directory entry for {part}")
            parent /= part
    return names


def changes(
    settings: config.Config,
    originals: Mapping[str, bytes | None],
    manifest: bytes,
    *,
    promotion: SourcePlan | None = None,
) -> dict[str, bytes]:
    """Plan edits against captured bytes, verifying the proposed source and runner before publication."""
    declarations = settings.toolchain.supplier_workflows
    if not declarations:
        return {}
    document = tomllib.loads(manifest.decode())
    if _source(document, PACKAGE) is not None:
        raise ValueError("supplier workflows require a published registry selection")
    declared = Version(next(iter(_requirements(document, PACKAGE)[0].specifier)).version)
    version = f"{declared.major}.{declared.minor}.{declared.micro}"
    if Version(version) != declared:
        raise ValueError(f"supplier workflows require an exact stable X.Y.Z release, got {declared}")
    selected = {}
    for name in paths(settings):
        payload = originals.get(name)
        if payload is None:
            raise ValueError(f"{name}: missing captured supplier workflow")
        path = Path(name)
        text = workflow_uses.decode_workflow(path, payload)
        runners, callers = targets(path, text, tuple(item for item in declarations if item.path == name))
        selected[name] = text, runners, callers
    provider = dependency_sources.HttpSourceProvider()
    published, uploads = dependency_sources._observe_pypi_release(RegistryRelease("python", PACKAGE, version), provider)
    if promotion is not None and published != promotion.verified:
        raise ValueError("supplier workflow release differs from the verified adoption candidate")
    tag = f"v{version}"
    distribution_names(tag, filenames=tuple(artifact.filename for artifact in published.artifacts))
    reusable = {item.reusable for item in declarations if item.reusable is not None}
    commit = _release_commit(provider, version, reusable) if reusable else ""
    if reusable and promotion is not None and promotion.attested_commit is not None:
        if GitCommit("python", PACKAGE, REPOSITORY, commit) != promotion.attested_commit:
            raise ValueError("reusable workflow tag differs from the attested supplier commit")
    isolated = any(item.reusable is None for item in declarations)
    cutoff = _cutoff(uploads) if isolated else ""
    uv = toolchain_config.uv_pin(document) if isolated else ""
    probes: set[str | None] = set()
    replacements = {}
    for name, (text, runners, callers) in selected.items():
        edits = {}
        for caller in callers:
            updates, previous = action_updates.pin_edits(caller, text, commit, tag)
            if caller.external is not None and previous.removeprefix("v") == version and caller.external.ref.lower() != commit:
                raise ValueError(f"{caller.location}: {caller.external.action} already names {tag} with a different commit {caller.external.ref}")
            edits.update(updates)
        for runner in runners:
            edits[runner.uv] = uv
            edits[runner.requirement] = f"{PACKAGE}=={version}"
            edits[runner.cutoff] = cutoff
            probes.add(runner.python)
        candidate = text
        for (start, end), value in sorted(edits.items(), reverse=True):
            candidate = candidate[:start] + value + candidate[end:]
        if candidate != text:
            workflow_uses.references(Path(name), candidate)
            replacements[name] = candidate.encode()
    for python in sorted(probes, key=str):
        _probe(settings.root, uv, version, cutoff, python)
    return replacements


def review(
    settings: config.Config,
    originals: Mapping[str, bytes | None],
    replacements: Mapping[str, bytes],
    *,
    dry_run: bool,
    apply_plan: str | None,
    managed_source: str | None = None,
) -> None:
    """Bind approval to the supplier declarations, before bytes and proposed changes."""
    names = set(paths(settings))
    if not names and managed_source is None:
        if apply_plan is not None:
            raise ValueError("supplier workflows changed since preview or are not configured")
        return
    manifest = settings.path(settings.deps.pyproject).relative_to(settings.root) if managed_source is not None else Path("pyproject.toml")
    inputs = names | replacements.keys() | {manifest.as_posix(), manifest.with_name("uv.lock").as_posix(), POLICY_FILE}
    identity = {
        "root": str(settings.root),
        "source": managed_source,
        "targets": [[item.path, item.job, item.reusable] for item in settings.toolchain.supplier_workflows],
        "before": {key: sha256(value) if (value := originals.get(key)) is not None else None for key in inputs},
        "after": {key: sha256(value) for key, value in replacements.items()},
    }
    plan = sha256(deterministic_json(identity))
    if dry_run:
        print(f"Plan ID: {plan}")
    elif apply_plan is not None and apply_plan != plan:
        raise ValueError("supplier adoption changed since preview; review a new plan")
    elif apply_plan is None and names.intersection(replacements):
        raise ValueError("review supplier workflow changes with --dry-run and use --apply-plan ID")


def _print_diff(originals: Mapping[str, bytes | None], edits: Mapping[str, bytes]) -> None:
    for name, payload in edits.items():
        print(console_text(files._text_diff(originals[name], payload, fromfile=name, tofile=name), sys.stdout), end="")


def managed_changes(
    settings: config.Config,
    captured: InputSnapshot,
    manifest: Path,
    promotion: SourcePlan | None,
    *,
    source: str,
    dry_run: bool,
    apply_plan: str | None,
) -> dict[Path, bytes]:
    """Review workflow changes and the verified source transition as one proposal."""
    root = settings.root
    inputs = dict(captured.files)
    planned = {}
    if promotion is not None:
        inputs.update(promotion.snapshot.files)
        planned = dict(promotion.writes)
    candidate = planned.get(manifest, inputs[manifest])
    if candidate is None:
        raise ValueError("missing supplier manifest")
    originals = {path.relative_to(root).as_posix(): value for path, value in inputs.items() if path.is_relative_to(root)}
    edits = changes(settings, originals, candidate, promotion=promotion)
    captured.verify()
    if promotion is not None:
        promotion.verify_inputs()
    if dry_run:
        _print_diff(originals, edits)
    replacements = {path.relative_to(root).as_posix(): value for path, value in planned.items()}
    review(settings, originals, replacements | edits, dry_run=dry_run, apply_plan=apply_plan, managed_source=source)
    return {root / name: value for name, value in edits.items()}


def check(settings: config.Config) -> int:
    """Check declared pins against the current exact project requirement without adoption."""
    if not settings.toolchain.supplier_workflows:
        raise ValueError("declare toolchain.supplier-workflows before checking workflow pins")
    manifest = settings.path(settings.deps.pyproject)
    captured = InputSnapshot.capture((manifest, *(settings.root / name for name in paths(settings))))
    source = dict(captured.files)[manifest]
    if source is None:
        raise ValueError("missing supplier manifest")
    originals = {path.relative_to(settings.root).as_posix(): value for path, value in captured.files if path != manifest}
    proposed = changes(settings, originals, source)
    captured.verify()
    _print_diff(originals, proposed)
    return int(bool(proposed))
