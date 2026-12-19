"""Check declared Actions pins for consistency without network access or writes."""

from collections.abc import Iterable
from pathlib import Path

from research_repo_tools.action_policy import TAG, ActionPolicy, load_policy
from research_repo_tools.workflow_uses import SHA, Use, decode_workflow, references, version_comment, workflow_paths


def check(root: Path, policy: Path, inputs: list[str]) -> int:
    """Check that policy-selected GitHub Actions use consistent pins across the given workflow paths."""
    declaration = load_policy(policy)
    if not declaration.consistency:
        raise ValueError(f"{policy}: actions check requires a nonempty consistency.actions list")
    scope = ", ".join(str(root / value) for value in inputs)
    selected = set(declaration.consistency)
    # An empty directory still needs an identity-and-scope diagnostic.
    try:
        paths = workflow_paths(root, inputs)
    except ValueError as error:
        raise ValueError(f"{error}; checking {', '.join(sorted(selected))} in configured scope: {scope}") from error
    validate_pins(policy, declaration, selected, scope, ((path, decode_workflow(path, path.read_bytes())) for path in paths))
    print(f"Actions pin consistency passed: {len(selected)} identities in {len(paths)} files; offline, no files changed.")
    return 0


def validate_pins(policy: Path, declaration: ActionPolicy, selected: set[str], scope: str, documents: Iterable[tuple[Path, str]]) -> None:
    """Check selected pins against a policy and the supplied on-disk or prospective YAML."""
    present: set[str] = set()
    pins: dict[str, tuple[str, str, Use]] = {}
    diagnostics: list[str] = []
    for path, text in documents:
        try:
            uses = references(path, text)
        except ValueError as error:
            diagnostics.append(str(error))
            continue
        for use in uses:
            if use.external is None or use.external.action not in selected:
                continue
            action, ref = use.external
            present.add(action)
            if SHA.fullmatch(ref) is None:
                diagnostics.append(f"{use.location}: {action}: expected a full commit SHA; found {ref!r}")
                continue
            try:
                tag = version_comment(use, text)[2]
                if TAG.fullmatch(tag) is None:
                    raise ValueError(f"{use.location}: {action}: invalid stable version comment {tag!r}")
            except ValueError as error:
                diagnostics.append(str(error))
                continue
            target = declaration.targets.get(action)
            if target is not None and target != "latest" and target != tag:
                diagnostics.append(f"{use.location}: {action}: version comment {tag!r} does not match explicit policy tag {target!r} in {policy}")
            sha = ref.lower()
            if action in declaration.reviewed_commits and declaration.reviewed_commits[action] != sha:
                diagnostics.append(f"{use.location}: {action}@{sha} # {tag} differs from the reviewed release in {policy}")
            if action in pins:
                expected_sha, expected_tag, first = pins[action]
                if (sha, tag) != (expected_sha, expected_tag):
                    diagnostics.append(f"{use.location}: inconsistent {action}@{sha} # {tag}; {first.location} has {action}@{expected_sha} # {expected_tag}")
            else:
                pins[action] = sha, tag, use
    for action in sorted(selected - present):
        diagnostics.append(f"{policy}: declared identity {action!r} is absent from configured scope: {scope}")
    if diagnostics:
        raise ValueError("\n".join(diagnostics))
