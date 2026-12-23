"""PEP 685 identities for Python extras in requirements and project tables."""

from collections.abc import Mapping

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


def requested_extras(requirement: Requirement) -> frozenset[str]:
    """Collapse equivalent case, hyphen, dot and underscore spellings."""
    return frozenset(canonicalize_name(name) for name in requirement.extras)


def extras_suffix(requirement: Requirement, *, include: str | None = None) -> str:
    """Format each requested extra once, in canonical order."""
    names = requested_extras(requirement)
    if include is not None:
        names = names | {canonicalize_name(include)}
    return f"[{','.join(sorted(names))}]" if names else ""


def extra_keys(extras: Mapping[str, object]) -> dict[str, str]:
    """Keep the original TOML keys for edits and reject ambiguous declarations."""
    keys = {}
    for name in extras:
        normalized = canonicalize_name(name)
        if normalized in keys:
            raise ValueError(f"duplicate normalized project extra: {keys[normalized]} and {name}")
        keys[normalized] = name
    return keys
