"""Common stable GitHub release discovery and transactional text publication."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from research_repo_tools.files import replace_many
from research_repo_tools.process import run_safe_command
from research_repo_tools.release_validation import parse_release_json

TAG = re.compile(r"v?(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\.(?P<patch>0|[1-9][0-9]*)")
_RELEASE_LIST_LIMIT = 1000


@dataclass(frozen=True)
class PublishedRelease:
    """A stable release's tag and timezone-aware publication time."""

    tag: str
    published_at: datetime


def normalize_tag(tag: object) -> str:
    """Validate the stable release tag and return its canonical v-prefixed spelling."""
    match = TAG.fullmatch(tag) if isinstance(tag, str) else None
    if match is None:
        raise ValueError(f"release tag must use stable vX.Y.Z form: {tag!r}")
    return f"v{match['major']}.{match['minor']}.{match['patch']}"


def _tag_version(tag: str) -> tuple[int, ...]:
    return tuple(map(int, normalize_tag(tag)[1:].split(".")))


def stable_published_releases(document: object) -> tuple[PublishedRelease, ...]:
    """Filter out drafts and prereleases and sort stable published releases newest by version."""
    if not isinstance(document, list):
        raise ValueError("GitHub releases must be an array")
    releases: dict[str, PublishedRelease] = {}
    for entry in document:
        if not isinstance(entry, dict):
            raise ValueError("GitHub release must be an object")
        if type(entry.get("isDraft")) is not bool or type(entry.get("isPrerelease")) is not bool:
            raise ValueError("GitHub release draft/prerelease flags must be booleans")
        if entry["isDraft"] or entry["isPrerelease"]:
            continue
        tag = entry.get("tagName")
        if not isinstance(tag, str):
            raise ValueError("GitHub release tagName must be a string")
        if TAG.fullmatch(tag) is None:
            continue
        published = entry.get("publishedAt")
        if not isinstance(published, str):
            raise ValueError("published stable release requires publishedAt")
        timestamp = datetime.fromisoformat(published)
        if timestamp.tzinfo is None:
            raise ValueError("release publication time must include a timezone")
        normalized = normalize_tag(tag)
        if normalized in releases:
            raise ValueError(f"duplicate published release: {tag}")
        releases[normalized] = PublishedRelease(normalized, timestamp)
    return tuple(releases[tag] for tag in sorted(releases, key=_tag_version, reverse=True))


def _stable_history(read: Callable[[str], object], *, canonical: bool = False) -> tuple[tuple[PublishedRelease, int], ...]:
    """Enumerate stable releases and provider IDs from complete repository history.

    The reader must propagate provider failures. Pagination is bounded and
    malformed or incomplete results are errors, never empty history.
    """
    from research_repo_tools.release_validation import _integer, read_pages

    def page(endpoint: str) -> dict[str, object]:
        entries = read(endpoint)
        if not isinstance(entries, list) or len(entries) > 100:
            raise ValueError("invalid stable release history page")
        return {"releases": entries}

    releases = read_pages(page, "releases", "releases")
    identifiers = [_integer(release.get("id"), "release history ID") for release in releases]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("release history changed during pagination")
    document = [
        {
            "tagName": release.get("tag_name"),
            "isDraft": release.get("draft"),
            "isPrerelease": release.get("prerelease"),
            "publishedAt": release.get("published_at"),
        }
        for release in releases
    ]
    stable = stable_published_releases(document)
    ids = {}
    for row, identifier in zip(releases, identifiers, strict=True):
        tag = row["tag_name"] if not row["draft"] and not row["prerelease"] else None
        if isinstance(tag, str) and TAG.fullmatch(tag):
            if canonical and tag != normalize_tag(tag):
                raise ValueError("series discovery requires canonical stable release tag names")
            ids[normalize_tag(tag)] = identifier
    return tuple((release, ids[release.tag]) for release in stable)


def require_first_release_history(read: Callable[[str], object]) -> None:
    """Require a successful enumeration with no published stable release."""
    if _stable_history(read):
        raise ValueError("first-release acquisition requires empty stable published release history; select the release again")


def _published_releases(root: Path, *, repository: str | None = None) -> tuple[PublishedRelease, ...]:
    arguments = ["release", "list", "--limit", str(_RELEASE_LIST_LIMIT), "--json", "tagName,isDraft,isPrerelease,publishedAt"]
    if repository is not None:
        from research_repo_tools.release_assets import _repository

        arguments.extend(["--repo", _repository(repository)])
    result = run_safe_command("gh", arguments, cwd=root)
    document = parse_release_json(result.stdout)
    if isinstance(document, list) and len(document) >= _RELEASE_LIST_LIMIT:
        raise ValueError(f"GitHub release listing reached its {_RELEASE_LIST_LIMIT}-release limit; independently select the applicable release history")
    return stable_published_releases(document)


def _publish_texts(updates: tuple[tuple[Path, str], ...]) -> None:
    replace_many({path: text.encode("utf-8") for path, text in updates})
