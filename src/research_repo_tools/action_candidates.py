"""Select exact Actions release candidates and edit their declared policy records."""

import tomllib
from dataclasses import dataclass
from pathlib import Path

from research_repo_tools.action_policy import ActionPolicy
from research_repo_tools.evidence import deterministic_json, sha256
from research_repo_tools.toml_source import replace_table_string
from research_repo_tools.tool_pins import STABLE
from research_repo_tools.workflow_uses import SHA, identity


@dataclass(frozen=True, slots=True)
class Candidate:
    """One exact upstream tag and the proposal's optional peeled commit."""

    tag: str
    commit: str | None


def select_candidates(policy: ActionPolicy, proposals: tuple[str, ...]) -> dict[str, Candidate]:
    """Expand an exact action or an unambiguous repository release group to its members."""
    selected: dict[str, Candidate] = {}
    for proposal in proposals:
        name, _, release = proposal.partition("@")
        tag, separator, sha = release.partition("=")
        if not STABLE.fullmatch(tag.removeprefix("v")) or separator and not SHA.fullmatch(sha):
            raise ValueError(f"{proposal!r}: expected ACTION@X.Y.Z or ACTION@vX.Y.Z with an optional =FULL_COMMIT_SHA")
        name = identity(name)
        if name in policy.targets:
            members = next((release.actions for release in policy.releases if name in release.actions), (name,))
        else:
            groups = [release.actions for release in policy.releases if name == "/".join(release.actions[0].split("/")[:2])]
            if not groups:
                raise ValueError(f"{name}: candidate requires a declared action target or release group")
            if len(groups) > 1:
                raise ValueError(f"{name}: ambiguous release group; select a declared member action")
            members = groups[0]
        candidate = Candidate(tag, sha.lower() if separator else None)
        for action in members:
            if action in selected:
                raise ValueError(f"{action}: overlapping release candidates")
            selected[action] = candidate
    return selected


def update_policy(original: bytes, policy: ActionPolicy, resolved: dict[str, tuple[str, str]]) -> bytes:
    """Edit explicit targets and reviewed groups while retaining selector spelling and comments."""
    text = original.decode("utf-8")
    for key in tomllib.loads(text)["actions"]:
        action = identity(key)
        if action in resolved and policy.targets[action] != "latest":
            text = replace_table_string(text, "actions", key, resolved[action][1])
    for index, release in enumerate(policy.releases):
        member = release.actions[0]
        if member in resolved:
            sha, tag = resolved[member]
            if release.tag == tag and release.commit != sha:
                raise ValueError(f"{member}: {tag} differs from its previously reviewed commit")
            text = replace_table_string(text, "consistency.releases", "tag", tag, index=index)
            text = replace_table_string(text, "consistency.releases", "commit", sha, index=index)
    return text.encode("utf-8")


def plan_id(policy: Path, resolved: dict[str, tuple[str, str]], tool_versions: dict[str, str], files: dict[Path, bytes]) -> str:
    """Bind the selection and complete file inventory to one before or after state."""
    return sha256(
        deterministic_json(
            {
                "policy": str(policy.absolute()),
                "actions": resolved,
                "tool_versions": tool_versions,
                "files": {str(path.absolute()): sha256(payload) for path, payload in files.items()},
            }
        )
    )
