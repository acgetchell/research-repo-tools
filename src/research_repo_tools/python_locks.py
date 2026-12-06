"""Reject decreases in retained uv lock resolutions before synchronizing them."""

import math
import re
import tomllib
from collections.abc import Iterator
from itertools import product
from pathlib import Path

from packaging.markers import Marker
from packaging.utils import canonicalize_name
from packaging.version import Version

type LockVersions = dict[str, dict[tuple[str, ...], set[Version]]]


def versions(payload: bytes | None, *, include_local: bool = False) -> LockVersions:
    """Read versions by name and universal resolution branch, without host filtering."""
    if payload is None:
        return {}
    data = tomllib.loads(payload.decode("utf-8"))
    packages = data.get("package")
    if type(data.get("version")) is not int or data["version"] != 1 or not isinstance(packages, list):
        raise ValueError("downgrade protection requires a valid version 1 uv.lock with package entries")
    result: LockVersions = {}
    for package in packages:
        if not isinstance(package, dict) or not isinstance(package.get("name"), str) or not isinstance(package.get("version"), str):
            raise ValueError("uv.lock package must declare a name and version")
        source = package.get("source")
        if not isinstance(source, dict):
            raise ValueError("uv.lock package must declare its source")
        if not include_local and set(source) & {"virtual", "editable"}:
            continue  # The local project's own release version is not an update target.
        markers = package.get("resolution-markers", [])
        if not isinstance(markers, list) or any(not isinstance(marker, str) for marker in markers):
            raise ValueError("uv.lock resolution-markers must be strings")
        branch = tuple(sorted(str(Marker(marker)) for marker in markers))
        result.setdefault(canonicalize_name(package["name"]), {}).setdefault(branch, set()).add(Version(package["version"]))
    return result


# For equality predicates on categorical marker variables, all unmentioned
# strings are equivalent. Enumerating these finite classes proves coverage on
# inactive platforms as well as the host. Other predicates remain conservative.
_CATEGORY = re.compile(
    r"(?P<key>implementation_name|os_name|platform_machine|platform_python_implementation|platform_system|sys_platform)"
    r' (?:==|!=) "(?P<value>[a-zA-Z0-9_.-]+)"| and | or |[()]'
)


def _matching_branches(branches: set[tuple[str, ...]]) -> Iterator[set[tuple[str, ...]]] | None:
    """Enumerate the branches active in each provably distinct environment."""
    categories: dict[str, set[str]] = {}
    parsed = {}
    for branch in branches:
        parsed[branch] = tuple(Marker(marker) for marker in branch)
        for marker in branch:
            position = 0
            while position < len(marker):
                match = _CATEGORY.match(marker, position)
                if match is None:
                    return None
                if key := match["key"]:
                    categories.setdefault(key, {""}).add(match["value"])
                position = match.end()
    if math.prod(map(len, categories.values())) > 4096:
        return None
    environments = (dict(zip(categories, combination, strict=True)) for combination in product(*categories.values()))
    return ({branch for branch, markers in parsed.items() if not markers or any(marker.evaluate(env) for marker in markers)} for env in environments)


def equivalent_resolution_markers(locked: list[str], selector: str) -> bool:
    """Prove that the union of the lock markers selects exactly the authorized environments."""
    branch = tuple(sorted({str(Marker(marker)) for marker in locked}))
    authorized = (selector,)
    if branch == authorized:
        return True
    if not branch:
        return False
    matches = _matching_branches({branch, authorized})
    return matches is not None and all((branch in active) == (authorized in active) for active in matches)


def _safe_refinement(old: dict[tuple[str, ...], set[Version]], new: dict[tuple[str, ...], set[Version]]) -> bool:
    matches = _matching_branches(old.keys() | new.keys())
    if matches is None:
        return False
    for matching in matches:
        before = {version for branch in matching for version in old.get(branch, ())}
        after = {version for branch in matching for version in new.get(branch, ())}
        if before and (not after or min(after) < max(before)):
            return False
    return True


def require_no_downgrades(original: bytes | None, lock: Path) -> None:
    """Compare all retained packages, including inactive platform forks and transitives.

    Changed partitions must cover every former platform at the same or a higher version.
    """
    before = versions(original)
    after = versions(lock.read_bytes())
    for name in sorted(before.keys() & after.keys()):
        old, new = before[name], after[name]
        if old == new:
            continue
        old_versions, new_versions = set.union(*old.values()), set.union(*new.values())
        if old.keys() == new.keys():
            allowed = all(old[branch] == new[branch] or min(new[branch]) >= max(old[branch]) for branch in old)
        elif () in new and min(new_versions) >= max(old_versions):
            # An unconditional resolution covers every former fork, including Python version ranges.
            allowed = True
        else:
            allowed = _safe_refinement(old, new)
        if not allowed:
            raise ValueError(
                f"refusing dependency downgrade or ambiguous branch change in {lock}: {name} "
                f"{', '.join(map(str, sorted(old_versions)))} -> {', '.join(map(str, sorted(new_versions)))}; "
                "review intentional downgrades or marker changes separately with uv"
            )


def active_versions(payload: bytes, name: str, environment: dict[str, str]) -> set[Version]:
    """Select the locked versions for the probed interpreter's marker environment."""
    return {
        version
        for branch, versions_in_branch in versions(payload).get(canonicalize_name(name), {}).items()
        if not branch or any(Marker(marker).evaluate(environment) for marker in branch)
        for version in versions_in_branch
    }
