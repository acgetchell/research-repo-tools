"""Resolve explicit Actions targets and publish narrowly scoped YAML edits."""

import base64
import re
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast
from urllib.parse import quote

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from research_repo_tools import action_candidates, config
from research_repo_tools.action_checks import validate_pins
from research_repo_tools.action_policy import TAG, ActionPolicy, parse_policy
from research_repo_tools.dependencies import _group_requirements
from research_repo_tools.files import _text_diff, replace_many
from research_repo_tools.process import run_safe_command
from research_repo_tools.release_validation import parse_release_json
from research_repo_tools.tool_pins import STABLE
from research_repo_tools.workflow_uses import SHA, Use, decode_workflow, references, version_comment, workflow_paths


def _api(endpoint: str, root: Path) -> object:
    output = run_safe_command("gh", ["api", endpoint], cwd=root, timeout=30).stdout
    try:
        return parse_release_json(output)
    except ValueError as error:
        raise ValueError(f"GitHub API returned invalid JSON for {endpoint}") from error


def resolve(action: str, target: str, root: Path) -> tuple[str, str]:
    """Resolve a stable release or explicit version tag, peeling annotated tags."""
    repository = "/".join(action.split("/")[:2])
    if target == "latest":
        release = _api(f"repos/{repository}/releases/latest", root)
        if not isinstance(release, dict) or release.get("draft") is not False or release.get("prerelease") is not False:
            raise ValueError(f"{action}: expected a published stable release")
        released_tag = release.get("tag_name")
        if not isinstance(released_tag, str) or TAG.fullmatch(released_tag) is None:
            raise ValueError(f"{action}: latest release must have a stable version tag")
        target = released_tag
    return resolve_tag(action, target, lambda endpoint: _api(endpoint, root)), target


def resolve_tag(action: str, target: str, lookup: Callable[[str], object]) -> str:
    """Require an exact ref and peel its bounded chain of annotated tags."""
    repository = "/".join(action.split("/")[:2])
    data = lookup(f"repos/{repository}/git/ref/tags/{quote(target, safe='')}")
    if not isinstance(data, dict) or data.get("ref") != f"refs/tags/{target}":
        raise ValueError(f"{action}: tag resolution did not return the exact requested tag {target}")
    obj = data.get("object")
    seen: set[str] = set()
    for _ in range(8):
        if not isinstance(obj, dict) or not isinstance(sha := obj.get("sha"), str) or SHA.fullmatch(sha) is None:
            raise ValueError(f"{action}: tag must resolve to a full commit SHA")
        if obj.get("type") == "commit":
            return cast(str, sha).lower()
        if obj.get("type") != "tag" or sha in seen:
            raise ValueError(f"{action}: unsupported or recursive tag object")
        seen.add(sha)
        data = lookup(f"repos/{repository}/git/tags/{sha}")
        if isinstance(data, dict) and data.get("sha", sha) != sha:
            raise ValueError(f"{action}: annotated tag object identity changed")
        obj = data.get("object") if isinstance(data, dict) else None
    raise ValueError(f"{action}: annotated tag depth exceeds limit")


def _tool_version(settings: config.Config, name: str) -> str:
    versions: set[str] = set()
    for table in (settings.toolchain.cargo, settings.toolchain.binaries):
        if name in table:
            versions.add(table[name])
    document = tomllib.loads(settings.path(settings.deps.pyproject).read_bytes().decode("utf-8"))
    groups = document.get("dependency-groups", {})
    if not isinstance(groups, dict):
        raise ValueError("dependency-groups must be a table")
    for group in groups:
        for entry in _group_requirements(groups, group):
            requirement = Requirement(entry)
            if canonicalize_name(requirement.name) == canonicalize_name(name):
                specifiers = list(requirement.specifier)
                if len(specifiers) != 1 or specifiers[0].operator != "==" or STABLE.fullmatch(specifiers[0].version) is None:
                    raise ValueError(f"wrapper compatibility requires an exact stable pin for {name}")
                versions.add(specifiers[0].version)
    for pin, tool in settings.deps.tools.items():
        if tool == name:
            text = settings.path(settings.deps.justfile).read_bytes().decode("utf-8")
            matches = re.findall(rf'(?m)^{re.escape(pin)}[ \t]*:=[ \t]*"([^"\r\n]+)"[ \t]*(?:#[^\r\n]*)?\r?$', text)
            if len(matches) != 1:
                raise ValueError(f"wrapper compatibility requires exactly one {pin} assignment")
            versions.update(matches)
    if len(versions) != 1 or any(STABLE.fullmatch(version) is None for version in versions):
        raise ValueError(f"wrapper compatibility requires one authoritative version for {name}; found {sorted(versions)}")
    return versions.pop()


def _compatible(action: str, sha: str, path: str, version: str, root: Path) -> None:
    repository = "/".join(action.split("/")[:2])
    data = _api(f"repos/{repository}/contents/{quote(path, safe='/')}?ref={sha}", root)
    if not isinstance(data, dict) or data.get("encoding") != "base64" or not isinstance(data.get("content"), str):
        raise ValueError(f"{action}: expected a base64 support inventory at {path}")
    try:
        content = base64.b64decode(data["content"].replace("\n", ""), validate=True).decode("utf-8")
    except (ValueError, UnicodeError) as error:
        raise ValueError(f"{action}: invalid support inventory") from error
    supported: set[str] = set()
    for line in content.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key = line.split()[0]
        if key in supported or (key != "latest" and STABLE.fullmatch(key) is None):
            raise ValueError(f"{action}: support inventory requires unique stable versions in the first column (or latest)")
        supported.add(key)
    if version not in supported:
        raise ValueError(f"{action}@{sha}: upstream {path} does not support tool version {version}; update the wrapper or use the shared scanner directly")


def _resolve_targets(
    root: Path,
    targets: Mapping[str, str],
    policy: ActionPolicy,
    selected: dict[str, action_candidates.Candidate],
) -> dict[str, tuple[str, str]]:
    resolved: dict[str, tuple[str, str]] = {}
    releases: dict[tuple[str, str], tuple[str, str]] = {}
    for action, target in sorted(targets.items()):
        release = "/".join(action.split("/")[:2]), target
        if release not in releases:
            releases[release] = resolve(action, target, root)
        sha, tag = releases[release]
        if selected:
            candidate = selected[action]
            if candidate.commit is not None and candidate.commit != sha:
                raise ValueError(f"{action}: {tag} resolves to {sha}, which differs from the proposed commit {candidate.commit}")
        elif action in policy.reviewed_commits and (sha, tag) != (policy.reviewed_commits[action], target):
            raise ValueError(f"{action}: upstream resolution differs from reviewed release {target}@{policy.reviewed_commits[action]}")
        resolved[action] = sha, tag
    return resolved


def pin_edits(use: Use, text: str, sha: str, tag: str) -> tuple[dict[tuple[int, int], str], str]:
    """Edit only a literal external SHA and the adjacent readable version token."""
    if use.external is None or SHA.fullmatch(use.external.ref) is None:
        raise ValueError(f"{use.location}: selected references must already use full commit SHAs")
    ref = use.external.ref
    start, end = use.start, use.end
    scalar = text[start:end]
    if use.shared or "\n" in scalar or "\r" in scalar:
        raise ValueError(f"{use.location}: updater requires single-line, unaliased uses scalars")
    if scalar not in {use.node.value, f"'{use.node.value}'", f'"{use.node.value}"'}:
        raise ValueError(f"{use.location}: updater requires an ordinary scalar without anchors, tags, or escapes")
    comment = version_comment(use, text)
    old_comment = str(comment[2])
    ref_start = start + scalar.rfind("@") + 1
    return {(ref_start, ref_start + len(ref)): sha, (end + comment.start(2), end + comment.end(2)): tag}, old_comment


def _workflow_edits(
    root: Path,
    texts: dict[Path, str],
    inventories: dict[Path, tuple[Use, ...]],
    resolved: dict[str, tuple[str, str]],
    checks: Mapping[str, tuple[str, str]],
    tool_versions: dict[str, str],
    *,
    exact_candidates: bool,
) -> tuple[dict[Path, bytes], list[str]]:
    replacements: dict[Path, bytes] = {}
    report: list[str] = []
    verified: set[tuple[str, str]] = set()
    for path, uses in inventories.items():
        text = texts[path]
        edits: dict[tuple[int, int], str] = {}
        for use in uses:
            if use.external is None or use.external.action not in resolved and use.external.action not in checks:
                report.append(f"Skipped {use.location}: outside selected external Actions scope")
                continue
            action, ref = use.external
            if SHA.fullmatch(ref) is None:
                raise ValueError(f"{use.location}: selected references must already use full commit SHAs")
            sha, tag = resolved.get(action, (ref, ""))
            if action in checks and (action, sha) not in verified:
                support, _ = checks[action]
                _compatible(action, sha, support, tool_versions[action], root)
                verified.add((action, sha))
            if action not in resolved:
                report.append(f"Unchanged {use.location}: retained wrapper supports the declared tool")
                continue
            updates, old_comment = pin_edits(use, text, sha, tag)
            if exact_candidates and old_comment == tag and ref.lower() != sha:
                raise ValueError(f"{use.location}: {action} already names {tag} with a different commit {ref}")
            edits.update(updates)
            changed = sha != ref or tag != old_comment
            report.append(f"{'Update' if changed else 'Unchanged'} {use.location}: {action} {ref} (# {old_comment}) -> {sha} (# {tag})")
        candidate = text
        for (start, end), replacement in sorted(edits.items(), reverse=True):
            candidate = candidate[:start] + replacement + candidate[end:]
        if candidate != text:
            if not exact_candidates:  # Candidate YAML is checked against its prospective policy below.
                references(path, candidate)
            replacements[path] = candidate.encode("utf-8")
    return replacements, report


def update(
    root: Path,
    policy: Path,
    inputs: list[str],
    *,
    dry_run: bool = False,
    check: bool = False,
    candidates: tuple[str, ...] = (),
    apply_plan: str | None = None,
    config_path: Path | None = None,
) -> int:
    """Update declared pins, or preview and apply a byte-bound plan for exact release candidates."""
    if apply_plan is not None and (not candidates or dry_run or check):
        raise ValueError("--apply-plan requires --candidate and apply mode")
    if candidates:
        if policy.is_symlink():
            raise ValueError(f"candidate policy must not be a symlink: {policy}")
        policy = policy.parent.resolve() / policy.name
    policy_bytes = policy.read_bytes()
    declaration = parse_policy(policy, policy_bytes)
    selected = action_candidates.select_candidates(declaration, candidates)
    targets = {action: candidate.tag for action, candidate in selected.items()} if selected else declaration.targets
    checks = declaration.compatibility
    paths = workflow_paths(root, inputs)
    originals = {path: path.read_bytes() for path in paths}
    texts = {path: decode_workflow(path, payload) for path, payload in originals.items()}
    inventories = {path: references(path, text) for path, text in texts.items()}
    present = {use.external.action for uses in inventories.values() for use in uses if use.external is not None}
    if missing := (targets.keys() | checks.keys()) - present:
        raise ValueError(f"selected Actions are absent from workflow scope: {', '.join(sorted(missing))}")
    if "zizmorcore/zizmor-action" in present and "zizmorcore/zizmor-action" not in checks:
        raise ValueError("retained zizmor-action requires a compatibility inventory; prefer the shared direct scanner (see #43)")

    def read_tool_versions() -> dict[str, str]:
        if not checks:
            return {}
        settings = config.load(config_path, root=root)
        return {action: _tool_version(settings, tool) for action, (_, tool) in sorted(checks.items())}

    tool_versions = read_tool_versions()
    resolved = _resolve_targets(root, targets, declaration, selected)
    replacements, report = _workflow_edits(root, texts, inventories, resolved, checks, tool_versions, exact_candidates=bool(selected))
    preview = dry_run or check or bool(selected) and apply_plan is None
    plan = None
    if selected:
        after_policy = action_candidates.update_policy(policy_bytes, declaration, resolved)
        validate_pins(
            policy,
            parse_policy(policy, after_policy),
            set(selected),
            ", ".join(inputs),
            ((path, decode_workflow(path, replacements[path]) if path in replacements else texts[path]) for path in paths),
        )
        if policy_bytes != after_policy:
            replacements[policy] = after_policy
        originals[policy] = policy_bytes
        before = action_candidates.plan_id(policy, resolved, tool_versions, originals)
        after = action_candidates.plan_id(policy, resolved, tool_versions, originals | replacements)
        plan = f"{before}.{after}"
        if apply_plan is not None and apply_plan != plan:
            # Replaying the reviewed plan on its exact final state is a no-op.
            if replacements or not re.fullmatch(rf"[0-9a-f]{{64}}\.{after}", apply_plan):
                raise ValueError("Actions plan changed since preview; review the new diff before applying")

    def verify_scope() -> None:
        if workflow_paths(root, inputs) != paths:
            raise ValueError("workflow scope changed during Actions resolution; reload and retry")
        if read_tool_versions() != tool_versions:
            raise ValueError("wrapper tool version changed during Actions resolution; reload and retry")

    if selected or replacements and not preview:
        verify_scope()
        if any(path.read_bytes() != original for path, original in originals.items()):
            raise ValueError("policy or workflow changed during Actions resolution; reload and retry")
    if replacements and not preview:
        replace_many(replacements, expected=originals, verify=verify_scope)
    if selected and preview:
        for path, payload in replacements.items():
            name = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
            print(_text_diff(originals[path], payload, fromfile=f"a/{name}", tofile=f"b/{name}"), end="")
    for line in report:
        print(line)
    if plan is not None and preview:
        print(f"Plan ID: {plan}")
    print(
        f"{'Preview' if preview else 'Applied'}: {len(replacements)} {'files' if selected else 'workflow files'} {'would change' if preview else 'changed'}; no Git operations."
    )
    return 1 if check and replacements else 0
