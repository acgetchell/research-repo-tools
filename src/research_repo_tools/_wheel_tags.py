"""Bound PEP 425 compressed tag expansion before allocating Tag objects."""

from collections.abc import Iterable
from math import prod

from packaging.tags import Tag, parse_tag
from packaging.utils import BuildTag, NormalizedName, parse_wheel_filename
from packaging.version import Version

from research_repo_tools import _dependency_limits as limits


def _tag_count(package: str, raw: str) -> int:
    limits.check_limit(package, "wheel.tag_bytes", len(raw.encode("utf-8")), limits.MAX_PATH_BYTES)
    fields = raw.split("-", 2)
    return prod(field.count(".") + 1 for field in fields)


def wheel_tags(package: str, headers: Iterable[str]) -> set[Tag]:
    """Charge repeated Tag headers as well as distinct expanded tags."""
    tags = set()
    total = 0
    for raw in headers:
        total += _tag_count(package, raw)
        limits.check_limit(package, "wheel.tags", total, limits.MAX_WHEEL_TAGS)
        tags.update(parse_tag(raw))
    return tags


def bounded_wheel_filename(filename: str) -> tuple[NormalizedName, Version, BuildTag, frozenset[Tag]]:
    """Apply the same expansion bound before packaging parses a registry filename."""
    limits.check_limit("wheel filename", "wheel.path_bytes", len(filename.encode("utf-8")), limits.MAX_PATH_BYTES)
    package = filename.partition("-")[0]
    raw = "-".join(filename.removesuffix(".whl").rsplit("-", 3)[-3:])
    limits.check_limit(package, "wheel.tags", _tag_count(package, raw), limits.MAX_WHEEL_TAGS)
    return parse_wheel_filename(filename)
