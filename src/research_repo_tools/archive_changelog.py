#!/usr/bin/env -S uv run
"""Archive completed minor series from CHANGELOG.md into per-minor files.

Parses the full CHANGELOG.md (produced by git-cliff + postprocess-changelog)
into version blocks, groups them by minor series (X.Y), and writes:

  - ``docs/archives/changelog/X.Y.md`` for each completed minor series
  - A trimmed ``CHANGELOG.md`` containing only the preamble, Unreleased,
    the active minor series, and an Archives link section

The active minor is detected from the first tagged release heading after
Unreleased.  All other minors are archived.

Usage:
    archive-changelog                      # default: CHANGELOG.md
    archive-changelog path/to/CHANGELOG.md
    archive-changelog --archive-dir docs/archives/changelog
"""

import argparse
import logging
import os
import re
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from functools import partial
from pathlib import Path

from research_repo_tools.files import _write_text_atomic, _write_texts_transactionally
from research_repo_tools.markdown import checked_references, heading_documents, reference_blocks, referenced_labels, relocate_links
from research_repo_tools.postprocess_changelog import (
    _changelog_prose,
    _has_local_fragment_link,
    normalize_entry_headings_text,
    postprocess_text,
)
from research_repo_tools.process import format_exception_diagnostics
from research_repo_tools.release_tags import SEMVER_PATTERN
from research_repo_tools.text_lines import _physical_lines

# Includes malformed version-like headings so they cannot become silent prose.
_VERSION_HEADING_CANDIDATE_RE = re.compile(r"^##\s+(?:\[|v?[0-9])")

# Matches one exact release heading with an optional ISO date.
_RELEASE_HEADING_RE = re.compile(rf"^## \[v?(?P<version>{SEMVER_PATTERN})\](?:\([^\s]+\))?(?: - (?P<date>[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}))?\s*$")
_UNRELEASED_HEADING_RE = re.compile(r"^## \[Unreleased\](?:\([^\s]+\))?\s*$")

# Matches a reference-style link definition: ``[label]: URL``

# Archive directory relative to the repository root.
_DEFAULT_ARCHIVE_DIR = "docs/archives/changelog"

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class HeadingDate:
    text: str
    start: int
    end: int

    def replace_in(self, line: str, released: str) -> str:
        return line[: self.start] + released + line[self.end :]


@dataclass(frozen=True, slots=True)
class ReleaseHeading:
    """Validated release identity and date location outside Markdown fences."""

    version: str
    line: int
    date_token: HeadingDate | None

    @property
    def date(self) -> str | None:
        return self.date_token.text if self.date_token is not None else None


@dataclass(frozen=True, slots=True)
class ParsedChangelog:
    """A changelog whose version-heading invariants have been established."""

    preamble: str
    unreleased: str | None
    version_blocks: tuple[tuple[str, str], ...]
    release_headings: tuple[ReleaseHeading, ...] = ()


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _minor_key(version: str) -> str:
    """Return the ``X.Y`` minor key for a semver version string.

    Parameters:
        version: A version string like ``0.7.2`` or ``1.2.3-rc.1``.

    Returns:
        The first two numeric components joined by a dot (e.g. ``0.7``).

    Raises:
        ValueError: If *version* does not contain at least two dot-separated components.
    """
    parts = version.split(".")
    if len(parts) < 2:
        msg = f"Expected a version with at least two components (X.Y), got: {version!r}"
        raise ValueError(msg)
    return f"{parts[0]}.{parts[1]}"


def _version_sort_key(label: str) -> tuple[bool, tuple[int, ...], tuple[tuple[int, int, str], ...]]:
    """Return a sort key for a version label that orders by semantic version.

    Non-numeric labels (e.g. ``unreleased``) sort after all numeric versions.
    Numeric parts are compared as integers so that ``0.10`` sorts after ``0.9``.

    Parameters:
        label: A version label like ``0.7.2``, ``0.10``, or ``unreleased``.

    Returns:
        A tuple suitable for use as a sort key.
    """
    label_without_build = label.split("+", 1)[0]
    core, separator, prerelease = label_without_build.partition("-")
    parts = core.split(".")
    try:
        nums = tuple(int(p) for p in parts)
    except ValueError:
        # Non-numeric labels ("unreleased") sort last (True > False).
        return (True, (), ())

    if not separator:
        prerelease_key: tuple[tuple[int, int, str], ...] = ((2, 0, ""),)
    else:
        prerelease_key = tuple((0, int(part), "") if part.isdecimal() else (1, 0, part) for part in prerelease.split("."))

    return (False, nums, prerelease_key)


def _is_strictly_older(version: str, preceding_version: str) -> bool:
    """Return whether *version* has lower SemVer precedence than its predecessor."""
    version_key = _version_sort_key(version)
    preceding_key = _version_sort_key(preceding_version)
    return version_key < preceding_key


def _extract_link_defs(text: str) -> tuple[str, dict[str, str]]:
    """Separate trailing reference-style link definitions from changelog text.

    git-cliff appends reference-style link definitions at the bottom of
    CHANGELOG.md for every version heading.  When the changelog is split
    into per-version blocks these definitions must be distributed to the
    correct output files so that headings like ``## [0.7.2]`` resolve and
    no unused definitions trigger markdownlint MD053.

    Parameters:
        text: The full changelog text.

    Returns:
        A 2-tuple of (*cleaned_text*, *link_defs*) where *link_defs* maps
        lowercase labels to their full definition lines.
    """
    lines = text.rstrip("\n").split("\n")
    link_defs: dict[str, str] = {}

    # Keep interior definitions with their original sections and detach complete
    # trailing definitions, including a destination or title on a subsequent line.
    blocks = reference_blocks(text)
    # Labels are document-wide until rotation separates the release sections.
    checked_references(blocks)
    ending_at = {block.end - 1: block for block in blocks if block.top_level}
    i = len(lines) - 1
    while i >= 0:
        line = lines[i]
        if i in ending_at:
            block = ending_at[i]
            link_defs[block.label] = block.source
            i = block.start - 1
        elif line.strip() == "":
            i -= 1
            continue
        else:
            break

    cleaned = "\n".join(lines[: i + 1])
    return cleaned.rstrip("\n") + "\n", link_defs


def _parse_release_heading(heading_line: str, line_number: int) -> ReleaseHeading:
    """Return a trusted release label, date, and source location."""
    release_match = _RELEASE_HEADING_RE.fullmatch(heading_line)
    if release_match is None:
        msg = f"Unrecognized changelog heading at line {line_number}: {heading_line!r}"
        raise ValueError(msg)

    date_token = None
    release_date = release_match.group("date")
    if release_date is not None:
        try:
            date.fromisoformat(release_date)
        except ValueError as err:
            msg = f"Invalid release date at line {line_number}: {release_date!r}"
            raise ValueError(msg) from err
        date_token = HeadingDate(release_date, *release_match.span("date"))

    return ReleaseHeading(release_match.group("version"), line_number, date_token)


def parse_changelog(text: str) -> ParsedChangelog:
    """Parse a full changelog into trusted preamble and version blocks.

    Parameters:
        text: The full contents of CHANGELOG.md.

    Returns:
        An immutable parsed changelog. ``unreleased`` is ``None`` when no
        ``## [Unreleased]`` block exists. Each item in ``version_blocks`` is a
        ``(semver_label, full_heading_block)`` pair in strict newest-first
        order.

    Raises:
        ValueError: If a reserved bracketed heading is unknown, a release
            label or date is invalid, headings are duplicated, ``Unreleased``
            is not first, or releases are not newest-first.
    """
    lines = text.split("\n")

    # Locate all ``## [`` headings.
    headings: list[int] = []
    archives_start: int | None = None
    for i, line in _changelog_prose(lines, require_closed=True):
        if line == "## Archives":
            archives_start = i if archives_start is None else archives_start
        if _VERSION_HEADING_CANDIDATE_RE.match(line):
            if archives_start is not None:
                raise ValueError(f"Release heading after Archives section at line {i + 1}")
            headings.append(i)

    if archives_start is not None:
        lines = lines[:archives_start]

    if not headings:
        return ParsedChangelog(text, None, ())

    preamble = "\n".join(lines[: headings[0]])

    unreleased: str | None = None
    version_blocks: list[tuple[str, str]] = []
    release_headings: list[ReleaseHeading] = []
    seen_versions: dict[str, int] = {}
    previous_version: str | None = None

    for heading_index, start in enumerate(headings):
        end = headings[heading_index + 1] if heading_index + 1 < len(headings) else len(lines)
        block = "\n".join(lines[start:end])

        heading_line = lines[start]
        line_number = start + 1
        if _UNRELEASED_HEADING_RE.fullmatch(heading_line):
            if unreleased is not None:
                msg = f"Duplicate Unreleased heading at line {line_number}"
                raise ValueError(msg)
            if heading_index != 0:
                msg = f"Unreleased heading must be the first version heading (line {line_number})"
                raise ValueError(msg)
            unreleased = block
            continue

        heading = _parse_release_heading(heading_line, line_number)
        version = heading.version

        if version in seen_versions:
            msg = f"Duplicate release heading {version!r} at line {line_number}; first seen at line {seen_versions[version]}"
            raise ValueError(msg)

        if previous_version is not None and not _is_strictly_older(version, previous_version):
            msg = f"Release heading out of order at line {line_number}: {version!r} must be older than preceding {previous_version!r}"
            raise ValueError(msg)

        seen_versions[version] = line_number
        previous_version = version
        version_blocks.append((version, block))
        release_headings.append(heading)

    return ParsedChangelog(preamble, unreleased, tuple(version_blocks), tuple(release_headings))


def require_preserved_releases(before: ParsedChangelog, after: ParsedChangelog) -> None:
    """Require text transformations to preserve every release identity and date."""
    if tuple((heading.version, heading.date) for heading in after.release_headings) != tuple(
        (heading.version, heading.date) for heading in before.release_headings
    ) or (after.unreleased is None) != (before.unreleased is None):
        raise ValueError("processing changed release headings")


def replace_release_date(text: str, version: str, released: str, *, required: bool = False) -> str:
    """Change only a real release heading's date, preserving links and examples."""
    if date.fromisoformat(released).isoformat() != released:
        raise ValueError("release date must use YYYY-MM-DD form")
    heading = next((heading for heading in parse_changelog(text).release_headings if heading.version == version), None)
    if heading is None:
        if required:
            raise ValueError(f"CHANGELOG.md has no release heading for {version}")
        return text
    if heading.date_token is None:
        raise ValueError(f"current-version heading at line {heading.line} must contain exactly one ISO release date")
    # Heading locations use LF boundaries; other Unicode separators are prose.
    lines = text.split("\n")
    lines[heading.line - 1] = heading.date_token.replace_in(lines[heading.line - 1], released)
    return "\n".join(lines)


def group_by_minor(
    version_blocks: Sequence[tuple[str, str]],
) -> dict[str, list[tuple[str, str]]]:
    """Group version blocks by their ``X.Y`` minor key.

    Preserves insertion order (newest first within each minor).

    Parameters:
        version_blocks: List of ``(version, block_text)`` pairs.

    Returns:
        An ordered dict mapping minor keys to their version blocks.
    """
    groups: dict[str, list[tuple[str, str]]] = {}
    for ver, block in version_blocks:
        key = _minor_key(ver)
        groups.setdefault(key, []).append((ver, block))
    return groups


# ---------------------------------------------------------------------------
# Writers
# ---------------------------------------------------------------------------


def _format_link_defs(link_defs: dict[str, str], labels: set[str]) -> str:
    """Return the subset of *link_defs* whose labels are in *labels*.

    The definitions are returned in reverse-sorted order (matching the
    convention that git-cliff uses: ``[unreleased]`` first, then newest
    version to oldest).
    """
    relevant = [link_defs[label] for label in sorted(link_defs, key=_version_sort_key, reverse=True) if label in labels]
    return "\n".join(relevant) if relevant else ""


def _append_link_defs(text: str, footer: dict[str, str] | None) -> str:
    """Supply a real CommonMark definition for each retained reference that still needs one."""
    blocks = reference_blocks(text)
    legacy = {block.start: block for block in blocks if block.legacy}
    supplied = reference_blocks("\n\n".join((footer or {}).values()))
    definitions = checked_references([*supplied, *blocks])
    # A legacy line is prose to CommonMark; its own label cannot justify a footer.
    body = "\n".join(line for row, line in enumerate(_physical_lines(text)) if row not in legacy) if legacy else text
    required = referenced_labels(body, definitions)
    required.difference_update(block.label for block in blocks if not block.legacy)
    footer_text = _format_link_defs({label: block.standalone for label, block in definitions.items()}, required)
    return text.rstrip("\n") + "\n\n" + footer_text + "\n" if footer_text else text


def _render_archive(
    minor: str,
    blocks: Sequence[tuple[str, str]],
    link_defs: dict[str, str] | None = None,
    *,
    preamble: str | None = None,
    keep_heading_targets: bool = False,
) -> str:
    """Render a single minor-series archive without publishing it."""
    parts = [f"# Changelog - {minor}.x\n" if preamble is None else preamble]
    for _ver, block in blocks:
        parts.append(block)

    text = _append_link_defs("\n".join(parts), link_defs)

    # Normalize archive output too; archived blocks can preserve historical
    # commit-body indentation that no longer appears in the trimmed root file.
    return postprocess_text(text, keep_heading_targets=keep_heading_targets)


def write_archive(
    archive_dir: Path,
    minor: str,
    blocks: list[tuple[str, str]],
    link_defs: dict[str, str] | None = None,
) -> Path:
    """Write an archive file for a single minor series.

    Parameters:
        archive_dir: Directory for archive files.
        minor: The ``X.Y`` minor key.
        blocks: Version blocks belonging to this minor, newest first, using
            the ``(semver_label, full_heading_block)`` shape returned by
            ``parse_changelog``. The archive writer preserves each provided
            block verbatim after the generated archive title.
        link_defs: Optional mapping of lowercase labels to reference-style
            link definition lines.  Only definitions matching versions in
            *blocks* are included.

    Returns:
        The path of the written archive file.
    """
    archive_dir.mkdir(parents=True, exist_ok=True)
    path = archive_dir / f"{minor}.md"

    _write_text_atomic(path, _render_archive(minor, blocks, link_defs))
    return path


def _existing_archive_updates(archive_dir: Path, excluded: set[Path] | None = None) -> list[tuple[Path, str]]:
    """Return required postprocessing updates for existing archives."""
    if not archive_dir.is_dir():
        return []

    excluded = excluded or set()
    updates: list[tuple[Path, str]] = []
    for path in sorted(archive_dir.glob("*.md")):
        if path in excluded:
            continue
        text = path.read_text(encoding="utf-8")
        processed = normalize_entry_headings_text(text)
        if processed != text:
            updates.append((path, processed))
    return updates


def _merge_archive(
    path: Path,
    minor: str,
    blocks: list[tuple[str, str]],
    definitions: dict[str, str],
    formatter: Callable[[str, Path], str] | None = None,
    retained_archives: Callable[[str, str, str], Iterator[str]] | None = None,
    *,
    keep_heading_targets: bool = False,
) -> str:
    """Retain earlier patches and reject conflicting already-retained content."""
    render = partial(_render_archive, minor, keep_heading_targets=keep_heading_targets)
    if path.is_symlink():
        raise ValueError(f"Changelog output must not be a symlink: {path}")
    if not path.exists():
        return render(blocks, definitions)
    if not path.is_file():
        raise IsADirectoryError(f"output path exists but is not a file: {path}")
    original, retained_definitions = _extract_link_defs(path.read_text(encoding="utf-8"))
    retained = parse_changelog(original)
    if retained.unreleased is not None or any(_minor_key(version) != minor for version, _ in retained.version_blocks):
        raise ValueError(f"archive contains releases outside its minor series: {path}")
    # Compare complete documents through the same formatter, with the same
    # introduction and output path. Formatting isolated blocks loses context
    # (reference links, heading levels, and list layout).
    incoming = render(blocks, definitions, preamble=retained.preamble)
    existing = render(retained.version_blocks, retained_definitions, preamble=retained.preamble)
    if formatter is not None:
        incoming = formatter(incoming, path)
        existing = formatter(existing, path)
    incoming, incoming_definitions = _extract_link_defs(incoming)
    existing, existing_definitions = _extract_link_defs(existing)
    incoming_blocks = dict(parse_changelog(incoming).version_blocks)
    existing_blocks = dict(parse_changelog(existing).version_blocks)
    changed = {v for v in incoming_blocks if v in existing_blocks and existing_blocks[v].strip() != incoming_blocks[v].strip()}
    unmatched = changed.copy()
    if unmatched and retained_archives is not None:
        for previous in retained_archives(minor, retained.preamble, existing):
            if formatter is not None:
                previous = formatter(previous, path)
            prior_blocks = parse_changelog(_extract_link_defs(previous)[0]).version_blocks
            unmatched.difference_update(v for v, b in prior_blocks if v in unmatched and b.strip() == existing_blocks[v].strip())
            if not unmatched:
                break
    if unmatched:
        raise ValueError(f"conflicting retained release {next(v for v in incoming_blocks if v in unmatched)} in {path}")
    merged = dict(retained.version_blocks)
    for version, block in blocks:
        if version in changed or version not in merged:
            merged[version] = block
    used = referenced_labels("\n".join(block for _, block in blocks), definitions)
    for label in used & definitions.keys():
        if label in existing_definitions and existing_definitions[label] != incoming_definitions.get(label):
            raise ValueError(f"conflicting retained reference {label!r} in {path}")
        retained_definitions[label] = definitions[label]
    ordered = sorted(merged.items(), key=lambda item: _version_sort_key(item[0]), reverse=True)
    return render(ordered, retained_definitions, preamble=retained.preamble)


def build_root(
    preamble: str,
    unreleased: str | None,
    active_blocks: list[tuple[str, str]],
    archived_minors: list[str],
    archive_dir_rel: str,
    *,
    link_defs: dict[str, str] | None = None,
    keep_heading_targets: bool = False,
) -> str:
    """Assemble the trimmed root CHANGELOG.md content.

    Parameters:
        preamble: Text before the first ``## `` heading.
        unreleased: The full Unreleased block, or ``None`` if absent.
        active_blocks: Version blocks for the active minor series.
        archived_minors: Sorted list of archived ``X.Y`` minor keys.
        archive_dir_rel: Relative path to the archive directory from the changelog file.
        link_defs: Reference definitions to retain when the root document uses them.
        keep_heading_targets: Preserve headings that another generated file may link to.

    Returns:
        The full text for the trimmed CHANGELOG.md.
    """
    parts: list[str] = [preamble]

    if unreleased not in (None, ""):
        parts.append(unreleased)

    for _ver, block in active_blocks:
        parts.append(block)

    if archived_minors:
        # Build the Archives section.
        archive_lines = ["## Archives\n"]
        archive_lines.append("Older releases are archived by minor series:\n")
        archive_lines.extend(f"- [{minor}.x]({archive_dir_rel}/{minor}.md)" for minor in archived_minors)
        archive_lines.append("")
        parts.append("\n".join(archive_lines))

    text = _append_link_defs("\n".join(parts), link_defs)
    return postprocess_text(text, keep_heading_targets=keep_heading_targets)


def _archive_dir_link_prefix(archive_dir: Path, changelog_parent: Path, *, warn_outside: bool = True) -> str:
    """Return the Markdown link prefix from a changelog to its archive directory."""
    try:
        return archive_dir.relative_to(changelog_parent).as_posix()
    except ValueError:
        try:
            archive_dir_rel = Path(os.path.relpath(archive_dir, changelog_parent)).as_posix()
        except ValueError as err:
            raise ValueError("Cannot link changelog archives across different filesystem roots") from err
        if warn_outside and (archive_dir_rel == ".." or archive_dir_rel.startswith("../") or Path(archive_dir_rel).is_absolute()):
            LOGGER.warning(
                "Archive directory %s is outside changelog directory %s; generated Markdown links use %s",
                archive_dir,
                changelog_parent,
                archive_dir_rel,
            )
        return archive_dir_rel


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def archive_changelog(
    changelog_path: Path,
    archive_dir: Path | None = None,
) -> None:
    """Split a changelog into root + per-minor archive files.

    Parameters:
        changelog_path: Path to the full CHANGELOG.md.
        archive_dir: Directory for archive files.  Defaults to
            ``docs/archives/changelog`` relative to *changelog_path*'s parent.
    """
    text = changelog_path.read_text(encoding="utf-8")
    _write_texts_transactionally(plan_archives(changelog_path, text, archive_dir))


MINOR_ARCHIVE = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.md")


def plan_archives(
    changelog_path: Path,
    text: str,
    archive_dir: Path | None = None,
    *,
    formatter: Callable[[str, Path], str] | None = None,
    retained_histories: Callable[[str], Iterator[str]] | None = None,
    rebuild: bool = False,
) -> list[tuple[Path, str]]:
    """Plan root and archive replacements from a candidate without writing files.

    Ordinary rotation checks retained history. A rebuild renders the archives
    from the supplied complete history. The caller handles obsolete archives.
    """
    if archive_dir is None:
        archive_dir = changelog_path.parent / _DEFAULT_ARCHIVE_DIR

    # Links from one generated file can address headings in another. Preserve
    # those targets, but allocate heading slugs within each physical document.
    keep_heading_targets = _has_local_fragment_link(text.split("\n"))
    # Separate trailing reference-style link definitions before parsing
    # so they can be distributed to the correct output files.
    text, link_defs = _extract_link_defs(text)

    parsed = parse_changelog(text)

    if not parsed.version_blocks:
        return [] if rebuild else _existing_archive_updates(archive_dir)

    groups = group_by_minor(parsed.version_blocks)
    minor_keys = list(groups.keys())

    def definitions_for_archive(preamble: str, footer: dict[str, str]) -> dict[str, str]:
        if "]:" not in preamble:
            return footer
        from research_repo_tools.changelog_notes import reference_definitions

        return reference_definitions(preamble + "\n\n" + "\n".join(footer.values()))

    archive_definitions = definitions_for_archive(parsed.preamble, link_defs) if len(minor_keys) > 1 else link_defs

    # Active minor = first minor that appears (newest release).
    active_minor = minor_keys[0]

    # Render every minor except the active one before publishing any output.
    archived_minors = [] if rebuild else [path.stem for path in archive_dir.glob("*.md") if MINOR_ARCHIVE.fullmatch(path.name)]
    planned_writes: list[tuple[Path, str]] = []
    relocation = _archive_dir_link_prefix(changelog_path.parent, archive_dir, warn_outside=False)

    def relocate(blocks: list[tuple[str, str]], links: dict[str, str], preamble: str) -> tuple[list[tuple[str, str]], dict[str, str]]:
        documents = heading_documents(preamble, changelog_path.name)
        rebase = partial(relocate_links, prefix=relocation, fragment_documents=documents)
        return [(version, rebase(block)) for version, block in blocks], {label: rebase(line) for label, line in links.items()}

    def retained_archives(minor: str, preamble: str, existing: str) -> Iterator[str]:
        assert retained_histories is not None
        for history in retained_histories(existing):
            old_text, links = _extract_link_defs(history)
            old = parse_changelog(old_text)
            grouped = group_by_minor(old.version_blocks)
            old_blocks, old_links = relocate(grouped.get(minor, []), definitions_for_archive(old.preamble, links), old.preamble)
            yield _render_archive(minor, old_blocks, old_links, preamble=preamble, keep_heading_targets=keep_heading_targets)

    for minor in minor_keys[1:]:
        archive_path = archive_dir / f"{minor}.md"
        blocks, definitions = relocate(groups[minor], archive_definitions, parsed.preamble)
        candidate = (
            _render_archive(minor, blocks, definitions, keep_heading_targets=keep_heading_targets)
            if rebuild
            else _merge_archive(
                archive_path,
                minor,
                blocks,
                definitions,
                formatter,
                retained_archives if retained_histories is not None else None,
                keep_heading_targets=keep_heading_targets,
            )
        )
        planned_writes.append((archive_path, candidate))
        archived_minors.append(minor)

    if not archived_minors:
        return [] if rebuild else _existing_archive_updates(archive_dir)

    archive_dir_rel = _archive_dir_link_prefix(archive_dir, changelog_path.parent)

    root_text = build_root(
        parsed.preamble,
        parsed.unreleased,
        groups[active_minor],
        sorted(set(archived_minors), key=_version_sort_key, reverse=True),
        archive_dir_rel,
        link_defs=link_defs,
        keep_heading_targets=keep_heading_targets,
    )

    planned_writes.append((changelog_path, root_text))
    planned_targets = {path for path, _text in planned_writes}
    if not rebuild:
        planned_writes.extend(_existing_archive_updates(archive_dir, planned_targets))
    return planned_writes


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``archive-changelog``."""
    parser = argparse.ArgumentParser(
        prog="archive-changelog",
        description="Archive completed minor series from CHANGELOG.md.",
        suggest_on_error=True,
        color=False,
    )
    parser.add_argument(
        "path",
        nargs="?",
        default="CHANGELOG.md",
        help="Path to CHANGELOG.md (default: CHANGELOG.md)",
    )
    parser.add_argument(
        "--archive-dir",
        default=None,
        help=f"Archive output directory (default: {_DEFAULT_ARCHIVE_DIR})",
    )
    args = parser.parse_args(argv)

    changelog = Path(args.path)
    if not changelog.is_file():
        print(f"Error: {changelog} not found", file=sys.stderr)
        return 1

    archive_dir = Path(args.archive_dir) if args.archive_dir else None
    try:
        archive_changelog(changelog, archive_dir)
    except BaseExceptionGroup as err:
        rollback_errors, unhandled = err.split((OSError, ValueError))
        if rollback_errors is not None:
            print(f"Error: {format_exception_diagnostics(err)}", file=sys.stderr)
        if unhandled is not None:
            raise unhandled from None
        return 1
    except (OSError, ValueError) as err:
        print(f"Error: {changelog}: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
