"""Canonical SemVer tags and read-only resolution of local release history."""

import re
import unicodedata
from pathlib import Path

from research_repo_tools.git_inspect import _resolve_local_commit

__all__ = ["resolve_semver_tag", "validate_semver"]

_GITHUB_TAG_ANNOTATION_LIMIT = 125000
_GITHUB_REPO_COMPONENT_RE = re.compile("^[A-Za-z0-9_.-]+$")
_NUMERIC_ID = r"(?:0|[1-9][0-9]*)"
_PRERELEASE_ID = rf"(?:{_NUMERIC_ID}|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
STABLE_PATTERN = rf"{_NUMERIC_ID}\.{_NUMERIC_ID}\.{_NUMERIC_ID}"
STABLE_TAG = re.compile(rf"v{STABLE_PATTERN}")
SEMVER_PATTERN = rf"{STABLE_PATTERN}(?:-{_PRERELEASE_ID}(?:\.{_PRERELEASE_ID})*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
_SEMVER_RE = re.compile(rf"v{SEMVER_PATTERN}")


def validate_semver(tag_version: str) -> None:
    """Raise ValueError unless the tag is a v-prefixed SemVer, including optional prerelease and build identifiers."""
    if not tag_version.isascii() or not _SEMVER_RE.fullmatch(tag_version):
        msg = f"Tag version should follow SemVer format 'vX.Y.Z' (e.g., v0.3.5, v1.2.3-rc.1). Got: {tag_version}"
        raise ValueError(msg)


def resolve_semver_tag(root: Path, tag: str) -> str:
    """Return the full commit ID of a local v-prefixed SemVer tag, including prereleases and builds."""
    validate_semver(tag)
    return _resolve_local_commit(root, f"refs/tags/{tag}")


def _github_repo_url(path: str) -> str:
    """Return a canonical GitHub URL for a validated two-component path."""
    normalized = path.strip("/").removesuffix(".git")
    components = normalized.split("/")
    if (
        len(components) != 2
        or any((component in {"", ".", ".."} for component in components))
        or any((_GITHUB_REPO_COMPONENT_RE.fullmatch(component) is None for component in components))
    ):
        msg = "Origin remote must identify exactly one GitHub owner and repository."
        raise ValueError(msg)
    return f"https://github.com/{components[0]}/{components[1]}"


def _heading_to_anchor(heading_line: str) -> str:
    """Convert a markdown heading line to a GitHub-compatible anchor slug."""
    from markdown_it import MarkdownIt

    heading = heading_line.removeprefix("## ").strip()
    inline = MarkdownIt("commonmark").parseInline(heading)[0]
    text = "".join(token.content for token in inline.children or () if token.type in {"text", "code_inline"})
    return "".join(char for char in text.strip().lower().replace(" ", "-") if char in "-_" or char.isalnum() or unicodedata.category(char).startswith("M"))
