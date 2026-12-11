"""Explicit benchmark release selection, independent of measurement and I/O."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, assert_never, overload

from research_repo_tools.release_discovery import PublishedRelease, _tag_version, normalize_tag

type PairMode = Literal["explicit", "published-latest", "infer-release", "current-vs-latest"]
type ReleaseOrder = Literal["published", "version"]

__all__ = ["ExplicitPair", "FirstRelease", "PairMode", "PairSelection", "ReleaseOrder", "ReleasePair", "parse_pair_selection", "resolve_pair"]


@dataclass(frozen=True, slots=True)
class FirstRelease:
    """A prospective release with no predecessor in the acquisition."""

    current: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "current", normalize_tag(self.current))


@dataclass(frozen=True, slots=True)
class ReleasePair:
    """Current and baseline release labels in comparison order."""

    current: str
    baseline: str

    def __post_init__(self) -> None:
        for name in ("current", "baseline"):
            object.__setattr__(self, name, normalize_tag(getattr(self, name)))

    @property
    def stem(self) -> str:
        """Return the current-vs-baseline filename stem used for retained comparisons."""
        return f"{self.current}-vs-{self.baseline}"


@dataclass(frozen=True, slots=True)
class ExplicitPair(ReleasePair):
    """Two distinct stable tags requested by the caller."""

    def __post_init__(self) -> None:
        ReleasePair.__post_init__(self)
        if self.current == self.baseline:
            raise ValueError("current and baseline releases must differ")


type PairSelection = ExplicitPair | Literal["published-latest", "infer-release", "current-vs-latest"]


def parse_pair_selection(mode: object, *, current: object = None, baseline: object = None) -> PairSelection:
    """Decode CLI or TOML fields into a complete selection before discovery."""
    if mode == "explicit":
        if not isinstance(current, str) or not isinstance(baseline, str):
            raise ValueError("explicit comparison requires both current and baseline tags")
        return ExplicitPair(current, baseline)
    if current is not None or baseline is not None:
        raise ValueError(f"explicit tags cannot be combined with {mode}")
    match mode:
        case "published-latest":
            return "published-latest"
        case "infer-release":
            return "infer-release"
        case "current-vs-latest":
            return "current-vs-latest"
        case _:
            raise ValueError(f"unknown release pair mode: {mode}")


@overload
def resolve_pair(
    selection: ExplicitPair | Literal["published-latest"], *, releases: Sequence[PublishedRelease] = (), order: ReleaseOrder = "published"
) -> ReleasePair: ...


@overload
def resolve_pair(
    selection: PairSelection, *, package_tag: str, releases: Sequence[PublishedRelease] = (), order: ReleaseOrder = "published"
) -> ReleasePair: ...


def resolve_pair(
    selection: PairSelection,
    *,
    package_tag: str | None = None,
    releases: Sequence[PublishedRelease] = (),
    order: ReleaseOrder = "published",
) -> ReleasePair:
    """Select explicit, latest-published, local, or prospective release pairs.

    Publication chronology and numeric version order are distinct, explicit
    policies. A published package compares with its predecessor in that order.
    A prospective package must be newer than the selected latest release.
    Only current-vs-latest permits the same release label on both sources.
    """
    if package_tag is not None:
        package_tag = normalize_tag(package_tag)
    if order not in {"published", "version"}:
        raise ValueError("release order must be published or version")
    if isinstance(selection, ExplicitPair):
        return ReleasePair(selection.current, selection.baseline)
    if selection not in ("published-latest", "infer-release", "current-vs-latest"):
        raise ValueError(f"unknown release pair mode: {selection}")
    if any(item.published_at.tzinfo is None for item in releases):
        raise ValueError("release timestamps must have a timezone")
    ordered = sorted(releases, key=lambda item: (item.published_at, _tag_version(item.tag)) if order == "published" else _tag_version(item.tag), reverse=True)
    tags = [normalize_tag(item.tag) for item in ordered]
    if len(tags) != len(set(tags)):
        raise ValueError("duplicate release tags")
    if not tags:
        raise ValueError("a published stable release is required")
    match selection:
        case "published-latest":
            if len(tags) < 2:
                raise ValueError("at least two published stable releases are required")
            return ReleasePair(tags[0], tags[1])
        case "current-vs-latest":
            if package_tag is None:
                raise ValueError("current-vs-latest requires a package tag")
            return ReleasePair(package_tag, tags[0])
        case "infer-release":
            if package_tag is None:
                raise ValueError("infer-release requires a package tag")
            if package_tag in tags:
                index = tags.index(package_tag)
                if index + 1 == len(tags):
                    raise ValueError(f"published release {package_tag} has no previous stable release")
                return ReleasePair(package_tag, tags[index + 1])
            if _tag_version(package_tag) <= _tag_version(tags[0]):
                raise ValueError(f"unpublished package {package_tag} must be newer than {tags[0]}")
            return ReleasePair(package_tag, tags[0])
        case _:
            assert_never(selection)
