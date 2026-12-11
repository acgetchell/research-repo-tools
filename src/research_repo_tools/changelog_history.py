"""Preserve published release sections from a maintainer-selected Git commit."""

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from markdown_it import MarkdownIt
from markdown_it.common.normalize_url import normalizeLink
from markdown_it.common.utils import normalizeReference

from research_repo_tools import archive_changelog as archive
from research_repo_tools import changelog_notes
from research_repo_tools.markdown import checked_references, heading_documents, reference_blocks, referenced_labels, relocate_destination, relocate_links
from research_repo_tools.source_exports import _git


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclass(frozen=True, slots=True)
class Section:
    """One release section with character offsets in its source and link definitions from the same file."""

    path: Path
    start: int
    end: int
    body: str
    definitions: dict[str, tuple[str, str]]
    fragment_documents: dict[str, str]

    def references_for(self, body: str) -> dict[str, tuple[str, str]]:
        """Resolve the labels in the supplied body against this file's definitions."""
        return {label: self.definitions[label] for label in referenced_labels(body, self.definitions)}

    def matches(self, body: str, references: dict[str, tuple[str, str]]) -> bool:
        """Compare prose independently of checkout EOLs and the delimiter before the next section."""
        retained = _lf(self.body).removesuffix("\n")
        expected = _lf(body).removesuffix("\n")
        return retained == expected and self.references_for(self.body) == references


def _sections(files: dict[Path, bytes]) -> dict[str, Section]:
    result = {}
    for path, payload in files.items():
        text = payload.decode("utf-8")
        # Keep character offsets in the original text, including CRLF and Unicode prose.
        offsets = [0, *(match.end() for match in re.finditer(r"\r\n|\r|\n", text)), len(text)]
        normalized = _lf(text)
        definitions = changelog_notes.reference_targets(normalized)
        cleaned, _ = archive._extract_link_defs(normalized)
        parsed = archive.parse_changelog(cleaned)
        documents = heading_documents(parsed.preamble, path.name) if path.name == "CHANGELOG.md" else {}
        for heading, (version, block) in zip(parsed.release_headings, parsed.version_blocks, strict=True):
            if version in result:
                raise ValueError(f"duplicate published release {version} in {path}")
            start = offsets[heading.line - 1]
            count = len(block.rstrip("\n").split("\n"))
            end = min(offsets[heading.line - 1 + count], len(text))
            result[version] = Section(path, start, end, text[start:end], definitions, documents)
    return result


def _reviewed(root: Path, commit: str) -> dict[Path, bytes]:
    try:
        _git(root, "merge-base", "--is-ancestor", commit, "HEAD")
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        raise ValueError(f"changelog.published-history commit {commit} must be an ancestor of HEAD") from error
    listing = _git(root, "ls-tree", "-rz", commit, "--", "CHANGELOG.md", "docs/archives/changelog")
    files = {}
    for entry in listing.split(b"\0")[:-1]:
        metadata, name = entry.split(b"\t", 1)
        path = root / name.decode("utf-8")
        if path != root / "CHANGELOG.md" and (path.parent != root / "docs/archives/changelog" or not archive.MINOR_ARCHIVE.fullmatch(path.name)):
            continue
        mode, kind, blob = metadata.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise ValueError(f"reviewed changelog must be a regular file: {path}")
        files[path] = _git(root, "cat-file", "blob", blob.decode("ascii"))
    if root / "CHANGELOG.md" not in files:
        raise ValueError(f"no reviewed CHANGELOG.md at {commit}")
    return files


def _located(section: Section, target: Path) -> tuple[str, dict[str, tuple[str, str]]]:
    references = section.references_for(section.body)
    if section.path == target:
        return section.body, references
    if section.path.name != "CHANGELOG.md" or not archive.MINOR_ARCHIVE.fullmatch(target.name):
        raise ValueError(f"unexpected published release relocation from {section.path} to {target}")
    prefix = archive._archive_dir_link_prefix(section.path.parent, target.parent, warn_outside=False)
    body = relocate_links(section.body, prefix, fragment_documents=section.fragment_documents)
    return body, {
        label: (normalizeLink(relocate_destination(href, prefix, fragment_documents=section.fragment_documents)), title)
        for label, (href, title) in references.items()
    }


def _heading_identity(line: str, definitions: dict[str, tuple[str, str]]):
    heading = archive._parse_release_heading(line, 1)
    references = {normalizeReference(label): {"href": href, "title": title} for label, (href, title) in definitions.items()}
    tokens = MarkdownIt("commonmark").parse(line, {"references": references})
    links = [
        (child.attrGet("href"), child.attrGet("title"))
        for token in tokens
        if token.type == "inline"
        for child in token.children or ()
        if child.type == "link_open"
    ]
    return heading.version, heading.date, links


def _restore_introduction(path: Path, original: str, introduction: str, releases: str) -> str:
    """Keep an existing introduction and its reference links when an archive grows."""
    available = checked_references(reference_blocks(original))
    used = referenced_labels(introduction, available)
    text = introduction + releases
    if used:
        text = archive._append_link_defs(text, {label: available[label].standalone for label in used})
    if referenced_labels(introduction, {block.label for block in reference_blocks(text)}) != used:
        raise ValueError(f"conflicting published reference in archive introduction: {path}")
    return text


def preserve(root: Path, commit: str, retained: dict[Path, bytes], outputs: dict[Path, bytes]) -> dict[Path, bytes]:
    """Verify both sides against reviewed history and splice back the authored bytes."""
    reviewed = _reviewed(root, commit)
    baseline, current, rendered = _sections(reviewed), _sections(retained), _sections(outputs)
    if not baseline:
        raise ValueError("reviewed changelog contains no published releases")
    replacements: dict[Path, list[tuple[int, int, str]]] = {}
    for version in sorted(baseline.keys() | current.keys()):
        if version not in current or version not in rendered:
            raise ValueError(f"missing retained or generated release {version}")
        existing, incoming = current[version], rendered[version]
        if version in baseline and not existing.matches(*_located(baseline[version], existing.path)):
            raise ValueError(f"conflicting retained release {version} in {existing.path} against reviewed commit {commit}")
        body, refs = _located(existing, incoming.path)
        if version not in baseline and not incoming.matches(body, refs):
            raise ValueError(f"conflicting retained release {version} in {existing.path}")
        heading, generated = body.splitlines()[0], incoming.body.splitlines()[0]
        if heading != generated and _heading_identity(heading, refs) != _heading_identity(generated, incoming.references_for(generated)):
            raise ValueError(f"conflicting published heading for {version}")
        if incoming.references_for(body) != refs:
            raise ValueError(f"conflicting published reference for {version} in {incoming.path}")
        replacements.setdefault(incoming.path, []).append((incoming.start, incoming.end, body))

    for path, edits in replacements.items():
        if path != root / "CHANGELOG.md" and path in reviewed:
            if {v for v, item in rendered.items() if item.path == path} == {v for v, item in baseline.items() if item.path == path}:
                current_archive = retained[path]
                if _lf(current_archive.decode("utf-8")) != _lf(reviewed[path].decode("utf-8")):
                    raise ValueError(f"conflicting retained archive against reviewed commit {commit}: {path}")
                outputs[path] = current_archive
                continue
        text = outputs[path].decode("utf-8")
        for start, end, body in sorted(edits, reverse=True):
            if body and not body.endswith(("\n", "\r")) and end < len(text):
                # A section originally at EOF may now precede another heading.
                body += "\r\n" if text.endswith("\r\n", start, end) else "\n"
            text = text[:start] + body + text[end:]
        if path != root / "CHANGELOG.md" and path in retained:
            original = retained[path].decode("utf-8")
            existing_start = min((item.start for item in current.values() if item.path == path), default=len(original))
            incoming_start = min(item.start for item in rendered.values() if item.path == path)
            text = _restore_introduction(path, original, original[:existing_start], text[incoming_start:])
        outputs[path] = text.encode("utf-8")
    # Restoring an archive introduction can introduce a definition that binds a
    # previously literal label in a release moved from the root changelog.
    preserved = _sections(outputs)
    if missing := rendered.keys() - preserved.keys():
        raise ValueError(f"missing published releases after restoring history: {', '.join(sorted(missing))}")
    for version, section in preserved.items():
        if section.references_for(section.body) != rendered[version].references_for(section.body):
            raise ValueError(f"conflicting published reference for {version} in {section.path}")
    return outputs
