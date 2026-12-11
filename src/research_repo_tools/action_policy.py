"""Consumer-owned Actions update selectors and offline consistency identities."""

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from research_repo_tools.workflow_uses import SHA, identity

TAG = re.compile(r"v?(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){0,2}")


def _policy_identity(value: object, section: str) -> str:
    try:
        return identity(value)
    except ValueError as error:
        raise ValueError(f"{section}.{value}: {error}") from error


def _identities(values: object, context: str) -> tuple[str, ...]:
    if not isinstance(values, (tuple, list)) or not all(isinstance(value, str) for value in values):
        raise ValueError(f"{context} must be a list of exact identities")
    actions = tuple(_policy_identity(value, context) for value in values)
    if len(set(actions)) != len(actions):
        raise ValueError(f"{context} contains duplicate identities")
    return actions


@dataclass(frozen=True, slots=True)
class ReviewedActionRelease:
    """One reviewed tag and peeled commit shared by action paths in one repository."""

    actions: tuple[str, ...]
    tag: str
    commit: str

    def __post_init__(self) -> None:
        actions = _identities(self.actions, "reviewed release actions")
        if not actions or len({"/".join(action.split("/")[:2]) for action in actions}) != 1:
            raise ValueError("each reviewed release requires actions from one repository")
        if not isinstance(self.tag, str) or not TAG.fullmatch(self.tag) or not isinstance(self.commit, str) or not SHA.fullmatch(self.commit):
            raise ValueError("reviewed release requires an explicit stable tag and full commit SHA")
        object.__setattr__(self, "actions", actions)
        object.__setattr__(self, "commit", self.commit.lower())


@dataclass(frozen=True, slots=True)
class ActionPolicy:
    """Upstream Action targets, wrapper compatibility checks, and identities whose pins must agree."""

    targets: Mapping[str, str]
    compatibility: Mapping[str, tuple[str, str]]
    consistency: tuple[str, ...]
    releases: tuple[ReviewedActionRelease, ...] = ()
    reviewed_commits: Mapping[str, str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.targets, Mapping) or not isinstance(self.compatibility, Mapping):
            raise ValueError("Actions targets and compatibility must be mappings")
        targets: dict[str, str] = {}
        for action, tag in self.targets.items():
            key = _policy_identity(action, "actions")
            if key in targets or not isinstance(tag, str) or (tag != "latest" and not TAG.fullmatch(tag)):
                raise ValueError(f"duplicate identity or unsupported target for {action}; use latest or a stable version tag")
            targets[key] = tag
        checks: dict[str, tuple[str, str]] = {}
        for action, check in self.compatibility.items():
            key = _policy_identity(action, "compatibility")
            if key in checks or not isinstance(check, (tuple, list)) or len(check) != 2:
                raise ValueError(f"compatibility.{action} requires one relative upstream path and tool name")
            path, tool = check
            if (
                not isinstance(path, str)
                or any(part in {"", ".", ".."} for part in path.split("/"))
                or "\\" in path
                or not isinstance(tool, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]+", tool)
            ):
                raise ValueError(f"compatibility.{action} requires a relative upstream path and tool name")
            checks[key] = path, tool
        consistency = _identities(self.consistency, "consistency.actions")
        if not isinstance(self.releases, (tuple, list)):
            raise ValueError("consistency.releases requires a sequence of reviewed releases")
        releases = tuple(self.releases)
        reviewed = {}
        for release in releases:
            if not isinstance(release, ReviewedActionRelease):
                raise ValueError("consistency.releases requires reviewed releases")
            for member in release.actions:
                if member in reviewed or member not in consistency or targets.get(member) != release.tag:
                    raise ValueError(f"{member} must select its reviewed tag exactly once in the consistency policy")
                reviewed[member] = release.commit
        object.__setattr__(self, "targets", MappingProxyType(targets))
        object.__setattr__(self, "compatibility", MappingProxyType(checks))
        object.__setattr__(self, "consistency", consistency)
        object.__setattr__(self, "releases", releases)
        object.__setattr__(self, "reviewed_commits", MappingProxyType(reviewed))


def load_policy(path: Path) -> ActionPolicy:
    """Read accepted Action targets, compatibility constraints, and the list of pins to check."""
    return parse_policy(path, path.read_bytes())


def parse_policy(path: Path, payload: bytes) -> ActionPolicy:
    """Validate the exact policy snapshot used to plan or verify edits."""
    try:
        data = tomllib.loads(payload.decode("utf-8"))
    except ValueError as error:
        raise ValueError(f"{path}: invalid Actions policy: {error}") from error
    if set(data) - {"actions", "compatibility", "consistency"} or not isinstance(data.get("actions"), dict):
        raise ValueError(f"{path}: expected [actions] and optional [compatibility]/[consistency] tables")
    compatibility = data.get("compatibility", {})
    if not isinstance(compatibility, dict):
        raise ValueError(f"{path}: compatibility must be a table")
    checks = {}
    for action, value in compatibility.items():
        if not isinstance(value, dict) or set(value) != {"path", "tool"}:
            raise ValueError(f"{path}: compatibility.{action} requires a relative upstream path and tool name")
        checks[action] = value["path"], value["tool"]
    consistency = data.get("consistency", {})
    if not isinstance(consistency, dict) or set(consistency) - {"actions", "releases"}:
        raise ValueError(f"{path}: consistency accepts actions and reviewed releases")
    entries = consistency.get("releases", [])
    if not isinstance(entries, list):
        raise ValueError(f"{path}: consistency.releases requires an array of tables")
    releases = []
    try:
        for release in entries:
            if not isinstance(release, dict) or set(release) != {"actions", "tag", "commit"}:
                raise ValueError("reviewed release requires actions, tag and commit")
            releases.append(ReviewedActionRelease(release["actions"], release["tag"], release["commit"]))
        return ActionPolicy(data["actions"], checks, consistency.get("actions", []), tuple(releases))
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error
