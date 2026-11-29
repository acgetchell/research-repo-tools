"""Declarative release selectors, shared by configuration and Python consumers."""

import ntpath
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath, PureWindowsPath
from typing import Literal

from packaging.utils import canonicalize_name


def dependency_names(value: object) -> tuple[str, ...]:
    """Parse an unambiguous selection of upstream tooling package names."""
    if not isinstance(value, (list, tuple)) or any(not isinstance(name, str) for name in value):
        raise ValueError("release.published-dependencies must be package names")
    result = tuple(canonicalize_name(name, validate=True) for name in value)
    if len(set(result)) != len(result):
        raise ValueError("release.published-dependencies contains duplicate package names")
    return result


def _relative_path(value: str, *, patterns: bool = False) -> str:
    if (
        not isinstance(value, str)
        or not value
        or "\\" in value
        or PureWindowsPath(value).drive
        or PurePosixPath(value).is_absolute()
        or any(
            part in {"", ".", ".."}
            or part.rstrip(" .").casefold() == ".git"
            or part.endswith((".", " "))
            or any(char in part for char in ':"<>|')
            or any(ord(char) < 32 or ord(char) == 127 or 0xD800 <= ord(char) <= 0xDFFF for char in part)
            or ntpath.isreserved(part)
            and (not patterns or not any(char in part for char in "*?["))
            for part in value.split("/")
        )
    ):
        raise ValueError(f"release path must be a normalized repository-relative path: {value!r}")
    return value


def relative_path(value: str) -> str:
    """Require a portable, normalized repository-relative file name."""
    return _relative_path(value)


@dataclass(frozen=True, slots=True)
class FixedValue:
    """A nonempty literal assertion, never a source for release edits."""

    value: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not self.value:
            raise ValueError("release rule value must be a nonempty string")


class ReleaseSource(StrEnum):
    """The release context field used to supply a metadata rule's replacement value."""

    VERSION = "version"
    TAG = "tag"
    PREVIOUS_TAG = "previous-tag"
    RELEASE_DATE = "release-date"


type RuleReplacement = FixedValue | ReleaseSource


def _parse_rule_replacement(value: object, source: object) -> RuleReplacement:
    """Convert the existing TOML alternatives into one exhaustive domain choice."""
    if (value is None) == (source is None):
        raise ValueError("release rule requires exactly one of value or source")
    if value is not None:
        if not isinstance(value, str):
            raise ValueError("release rule value must be a nonempty string")
        return FixedValue(value)
    if not isinstance(source, str):
        raise ValueError("release rule source must be a string")
    return ReleaseSource(source)


@dataclass(frozen=True, slots=True)
class ReleaseRule:
    """Select exactly ``count`` nonempty named ``value`` captures in one file.

    Patterns use Python MULTILINE regex syntax. ``exclude`` filters complete
    matches, allowing historical artifact links beside active links to survive.
    Fixed values are assertions only; source values contribute release edits.
    """

    path: str
    pattern: str
    replacement: RuleReplacement
    count: int = 1
    exclude: str | None = None

    def __post_init__(self) -> None:
        relative_path(self.path)
        if not isinstance(self.replacement, (FixedValue, ReleaseSource)):
            raise ValueError("release rule replacement must be FixedValue or ReleaseSource")
        if type(self.count) is not int or self.count < 1:
            raise ValueError("release rule count must be a positive integer")
        if not isinstance(self.pattern, str) or not self.pattern:
            raise ValueError("release rule pattern must be a nonempty string")
        try:
            pattern = re.compile(self.pattern, re.MULTILINE)
            if "value" not in pattern.groupindex:
                raise ValueError("release rule pattern must contain a named (?P<value>...) group")
            if self.exclude is not None:
                if not isinstance(self.exclude, str) or not self.exclude:
                    raise ValueError("release rule exclude must be a nonempty pattern")
                re.compile(self.exclude)
        except re.error as error:
            raise ValueError(f"invalid release rule pattern: {error}") from error

    def matches(self, text: str) -> tuple[re.Match[str], ...]:
        """Find eligible matches and require the configured count and a nonempty captured value for each."""
        matches = tuple(
            match for match in re.finditer(self.pattern, text, re.MULTILINE) if self.exclude is None or re.search(self.exclude, match.group(0)) is None
        )
        if len(matches) != self.count:
            raise ValueError(f"{self.path}: release rule requires exactly {self.count} matches; found {len(matches)}: {self.pattern}")
        if any(not match.group("value") for match in matches):
            raise ValueError(f"{self.path}: release rule captured an empty or missing value")
        return matches


@dataclass(frozen=True, slots=True)
class ReleasePolicy:
    """Consumer rules for release tags, dates, file updates, changelogs, and upstream dependencies."""

    date_policy: Literal["today", "declared"] = "today"
    final_changelog: bool = False
    required_files: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    rules: tuple[ReleaseRule, ...] = ()
    tag_policy: Literal["normalized-stable", "canonical-stable"] = "normalized-stable"
    published_dependencies: tuple[str, ...] = ()
    # Derived from the native evidence policy when selecting a package for release.
    package_path: str = ""
    package_kind: Literal["auto", "cargo", "python"] = "auto"

    def __post_init__(self) -> None:
        if self.package_path != "":
            relative_path(self.package_path)
        if self.package_kind not in ("auto", "cargo", "python"):
            raise ValueError("release package kind must be auto, cargo or python")
        object.__setattr__(self, "published_dependencies", dependency_names(self.published_dependencies))
        if not isinstance(self.tag_policy, str) or self.tag_policy not in {"normalized-stable", "canonical-stable"}:
            raise ValueError("tag policy must be normalized-stable or canonical-stable")
        if self.date_policy not in ("today", "declared") or type(self.final_changelog) is not bool:
            raise ValueError("invalid release date or final-changelog policy")
        for name in ("required_files", "exclude", "rules"):
            values = getattr(self, name)
            if isinstance(values, (str, bytes)):
                raise ValueError(f"release {name} must be a sequence of entries")
            object.__setattr__(self, name, tuple(values))
        for path in self.required_files:
            relative_path(path)
        for pattern in self.exclude:
            _relative_path(pattern, patterns=True)
        for rule in self.rules:
            if not isinstance(rule, ReleaseRule):
                raise ValueError("release rules must be ReleaseRule instances")
            if self.excludes(rule.path):
                raise ValueError(f"release rule selects excluded historical file: {rule.path}")

    def excludes(self, path: str) -> bool:
        """Match root-relative POSIX glob patterns against historical files."""
        return any(PurePosixPath(path).full_match(pattern) for pattern in self.exclude)
