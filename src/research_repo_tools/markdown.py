"""Generated Markdown links and portable relocation between directories."""

import os
import posixpath
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote

from research_repo_tools.postprocess_changelog import (
    MAX_LINE_WIDTH,
    _backtick_span_end,
    _balanced_delimiter_end,
    _reflow_line,
    heading_anchors,
)
from research_repo_tools.text_lines import _physical_lines

if TYPE_CHECKING:
    from markdown_it import MarkdownIt
    from markdown_it.token import Token


class _GeneratedLinks:
    """Keep long generated links separate from their indivisible destinations.

    Labels are already Markdown-escaped and destinations already URL-encoded.
    Reserve reference uses in surrounding/prose text, excluding the old generated
    section so repeated publication chooses the same names. Short links retain
    their established spelling. Long destinations are never shortened or split.
    """

    def __init__(self, reserved: str) -> None:
        self._reserved = {match.casefold() for match in re.findall(r"\[\s*(rrt-performance-link-[0-9]+)\s*\]", reserved, re.IGNORECASE)}
        self._references: dict[str, str] = {}

    def render(self, label: str, destination: str, *, prefix: str = "", image: bool = False) -> str:
        start = prefix + ("!" if image else "") + f"[{label}]"
        inline = f"{start}({destination})"
        if len(inline) <= MAX_LINE_WIDTH:
            return inline
        if destination not in self._references:
            index = len(self._references) + 1
            while (name := f"rrt-performance-link-{index}") in self._reserved:
                index += 1
            self._reserved.add(name)
            self._references[destination] = name
        return f"{start}[{self._references[destination]}]"

    def definitions(self) -> str:
        # The newline before the destination is valid Markdown and survives
        # rumdl formatting. Angle brackets also protect parentheses in URLs.
        return "".join(f"\n[{name}]:\n  <{destination}>\n" for destination, name in self._references.items())


def _wrapped_html_element(value: str, tag: str) -> str:
    """Wrap escaped report text without introducing visible characters.

    Comments carry physical newlines, including inside an indivisible value.
    Entities and the renderer's explicit line-break elements remain atomic.
    """
    lines = []
    line = f"<{tag}>"
    for token in re.findall(r"&(?:#[0-9]+|#x[0-9a-fA-F]+|[A-Za-z]+);|<br>|.", value):
        if len(line) + len(token) > MAX_LINE_WIDTH - 6:
            lines.append(line + "<!--")
            line = "-->"
        line += token
    lines.append(line + f"</{tag}>")
    return "\n".join(lines)


def _generated_report_layout(source: list[str]) -> str:
    """Format our escaped report grammar; this is not a general Markdown parser.

    Wide tables use HTML so physical line wrapping preserves each displayed
    cell. Recorded URLs in cells are plain data, not Markdown autolinks.
    """
    result: list[str] = []
    index = 0
    while index < len(source):
        line = source[index]
        if line.startswith("| "):
            table = []
            while index < len(source) and source[index].startswith("| "):
                table.append(source[index])
                index += 1
            if any(len(row) > MAX_LINE_WIDTH or re.search(r"https?://", row) for row in table):
                result.extend(["<table>", "<thead>", "<tr>"])
                result.extend(_wrapped_html_element(cell, "th") for cell in table[0][2:-2].split(" | "))
                result.extend(["</tr>", "</thead>", "<tbody>"])
                for row in table[2:]:
                    result.append("<tr>")
                    result.extend(_wrapped_html_element(cell, "td") for cell in row[2:-2].split(" | "))
                    result.append("</tr>")
                result.extend(["</tbody>", "</table>"])
            else:
                result.extend(table)
            continue
        if line.startswith("- ") and result and result[-1] and not result[-1].startswith(("- ", "  ")):
            result.append("")
        result.append(_reflow_line(line))
        index += 1
    return "\n".join(result) + "\n"


@dataclass(frozen=True, slots=True)
class ReferenceDefinition:
    """A parsed link definition with its source range and a spelling suitable for use outside its original block."""

    label: str
    href: str
    title: str
    start: int
    end: int
    source: str
    standalone: str
    legacy: bool
    top_level: bool = True


def checked_references(blocks: Iterable[ReferenceDefinition], required: set[str] | None = None) -> dict[str, ReferenceDefinition]:
    """Select the first spelling for each label and reject conflicting destinations or titles."""
    selected = {}
    for block in blocks:
        if required is not None and block.label not in required:
            continue
        previous = selected.setdefault(block.label, block)
        if (previous.href, previous.title) != (block.href, block.title):
            raise ValueError(f"Conflicting reference definitions for {block.label!r}")
    return selected


def _literal_reference_line(parser: MarkdownIt, token: Token, row: int) -> bool:
    """Check a legacy definition's position in inline code or HTML using the same Markdown parser."""
    if not any(child.type in {"code_inline", "html_inline"} for child in token.children or []):
        return False
    marker = "RRTREFERENCE"
    while marker in token.content:
        marker += "X"
    lines = token.content.split("\n")
    lines[row] = lines[row].replace("[", "[" + marker, 1)
    inline = parser.parseInline("\n".join(lines))[0]
    return any(child.type in {"code_inline", "html_inline"} and marker in child.content for child in inline.children or [])


def _reference_tokens(text: str, lines: list[str]) -> tuple[list[Token], list[Token]]:
    """Read CommonMark blocks and recognize the one-line references used by older changelogs."""
    from markdown_it import MarkdownIt
    from markdown_it.rules_block import StateBlock, reference

    def capture_source(state: StateBlock, start: int, end: int, silent: bool) -> bool:
        matched = reference(state, start, end, silent)
        if matched and not silent:
            # The parser still has the list/blockquote context here. Keep the
            # original definition minus its container for use in another block.
            state.tokens[-1].meta["standalone"] = state.getLines(start, state.line, state.blkIndent, False)
        return matched

    parser = MarkdownIt("commonmark", {"inline_definitions": True})
    parser.block.ruler.at("reference", capture_source)
    tokens = parser.parse(text)
    definitions = []
    for token in tokens:
        if token.type == "definition" and token.map is not None:
            definitions.append(token)
        elif token.type == "inline" and token.map is not None:
            # A definition immediately after prose is a lazy paragraph continuation
            # in CommonMark. Only retry a candidate prose line, never a code block.
            for row in range(*token.map):
                if re.match(r"^ {0,3}\[[^\]\n]+\]:[ \t]*\S", lines[row]) and not _literal_reference_line(parser, token, row - token.map[0]):
                    for definition in parser.parse(lines[row]):
                        if definition.type == "definition":
                            definition.meta["legacy"] = True
                            definition.map = [row, row + 1]
                            # Re-parsing one line loses its container. The inline
                            # token sits one level below the original paragraph.
                            definition.level = token.level - 1
                            definitions.append(definition)
    return tokens, definitions


def reference_blocks(text: str, *, top_level_only: bool = False) -> list[ReferenceDefinition]:
    """Read reference definitions with their original lines and resolved link meaning."""
    if "]:" not in text:
        return []
    lines = _physical_lines(text)
    _, definitions = _reference_tokens(text, lines)
    result = []
    for token in definitions:
        if token.map is not None and (not top_level_only or token.level == 0):
            start, end = token.map
            result.append(
                ReferenceDefinition(
                    token.meta["id"].casefold(),
                    token.meta["url"],
                    token.meta["title"],
                    start,
                    end,
                    "\n".join(lines[start:end]),
                    token.meta["standalone"],
                    token.meta.get("legacy", False),
                    token.level == 0,
                )
            )
    return result


def referenced_labels(text: str, available: Collection[str]) -> set[str]:
    """Return known reference labels used by Markdown links and images, including nested images."""
    from markdown_it import MarkdownIt
    from markdown_it.common.utils import normalizeReference

    if not available:
        return set()
    labels = {normalizeReference(name): name for name in available}
    # Only label usage matters here. Give the parser a destination for each
    # known label so it can distinguish references from code and inline links.
    references = dict.fromkeys(labels, {"href": "#", "title": ""})
    tokens = MarkdownIt("commonmark", {"store_labels": True}).parse(text, {"references": references})
    used = set()
    while tokens:
        token = tokens.pop()
        if token.type in {"link_open", "image"} and (label := token.meta.get("label")) in labels:
            used.add(labels[label])
        if token.children is not None:
            tokens.extend(token.children)
    return used


def heading_documents(preamble: str, filename: str) -> dict[str, str]:
    """Map the introduction's heading fragments to the document that retains them."""
    return {anchor: filename for _, _, anchor, _ in heading_anchors(preamble)}


def relocate_destination(value: str, prefix: str, *, fragment_documents: Mapping[str, str] | None = None) -> str:
    """Rebase a document-relative Markdown destination while preserving query and fragment."""
    if value.startswith("#") and fragment_documents is not None and (source := fragment_documents.get(unquote(value[1:]))) is not None:
        return quote(posixpath.join(prefix, source), safe="/") + value
    if not value or value.startswith(("/", "#", "?")) or re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", value):
        return value
    path, *suffix = re.split(r"(?=[?#])", value, maxsplit=1)
    return posixpath.normpath(posixpath.join(quote(prefix, safe="/"), path)) + "".join(suffix)


def relocate_links(text: str, prefix: str, *, fragment_documents: Mapping[str, str] | None = None) -> str:
    """Rebase relative inline/image/reference destinations, keeping code opaque.

    Fragments with an identified source document stay bound to that document.
    Escapes, query strings, fragments and optional link titles are preserved.
    """

    return _map_link_destinations(text, lambda value: relocate_destination(value, prefix, fragment_documents=fragment_documents))


def existing_archive_link_targets(text: str, source: Path) -> set[str]:
    """Identify real targets reached through a not-yet-created archive directory."""
    targets: set[str] = set()

    def record(value: str) -> str:
        if value.startswith("../"):
            relative = unquote(re.split(r"[?#]", value, maxsplit=1)[0])
            parent = source.parent
            while relative.startswith("../") and not parent.is_dir():
                parent = parent.parent
                relative = relative[3:]
            if Path(relative).anchor:
                return value
            path = parent / relative
            if path.is_file():
                targets.add(os.path.abspath(path))
            elif path.is_dir():
                targets.add(Path(os.path.abspath(path)).as_posix().rstrip("/") + "/")
        return value

    _map_link_destinations(text, record)
    return targets


def _map_link_destinations(text: str, destination: Callable[[str], str]) -> str:
    from html import escape

    from markdown_it.common.normalize_url import normalizeLink
    from markdown_it.helpers import parseLinkDestination

    def target(value: str) -> str:
        start = len(value) - len(value.lstrip(" \t"))
        parsed = parseLinkDestination(value, start, len(value))
        if not parsed.ok:
            return value
        href = normalizeLink(parsed.str)
        moved = destination(href)
        if moved == href:
            return value
        # Preserve the original escaping and angle delimiters whenever prepending
        # the path still spells the intended destination.
        angle = value.startswith("<", start)
        raw = value[start + 1 : parsed.pos - 1] if angle else value[start : parsed.pos]
        spelling = moved.removesuffix(href) + raw if href and moved.endswith(href) else destination(raw)
        replacement = f"<{spelling}>" if angle else spelling
        check = parseLinkDestination(replacement, 0, len(replacement))
        if not check.ok or check.pos != len(replacement) or normalizeLink(check.str) != moved:
            replacement = "<" + escape(moved, quote=False).replace("\\", "&#92;") + ">"
        return value[:start] + replacement + value[parsed.pos :]

    # CommonMark block parsing distinguishes nested/continued list content
    # from indented code. Its line maps count physical CR, LF and CRLF only.
    lines = re.split(r"(?<=\n)|(?<=\r)(?!\n)", text)
    tokens, definitions = _reference_tokens(text, lines)
    code_lines = {index for token in tokens if token.type in {"fence", "code_block"} and token.map is not None for index in range(*token.map)}
    # Rebase only the destination of a definition. Labels and titles may span
    # lines and contain text that resembles another Markdown link.
    definition_targets: dict[int, int | None] = {}
    for token in definitions:
        if token.map is None:
            continue
        definition_targets.update(dict.fromkeys(range(*token.map)))
        label_lines = token.meta["label"].split("\n")
        row = token.map[0] + len(label_lines) - 1
        _, separator, rest = lines[row].partition(label_lines[-1] + "]:")
        if not separator:
            raise ValueError("cannot locate the Markdown reference destination")
        if rest.strip(" \t\r\n"):
            column = len(lines[row]) - len(rest.lstrip(" \t"))
        else:
            row += 1
            column = len(lines[row]) - len(lines[row].lstrip(" \t>"))
        definition_targets[row] = column
    output = []
    for index, line in enumerate(lines):
        if index in code_lines:
            output.append(line)
            continue
        if index in definition_targets:
            column = definition_targets[index]
            output.append(line if column is None else line[:column] + target(line[column:]))
            continue
        pieces = []
        position = 0
        while position < len(line):
            if line[position] == "\\" and position + 1 < len(line):
                pieces.append(line[position : position + 2])
                position += 2
                continue
            if line[position] == "`" and (end := _backtick_span_end(line, position)) is not None:
                pieces.append(line[position:end])
                position = end
                continue
            if line[position] == "[":
                label = _balanced_delimiter_end(line, position, "[", "]")
                if label is not None and label < len(line) and line[label] == "(":
                    end = _balanced_delimiter_end(line, label, "(", ")")
                    if end is not None:
                        pieces.append(line[position : label + 1] + target(line[label + 1 : end - 1]) + ")")
                        position = end
                        continue
            pieces.append(line[position])
            position += 1
        output.append("".join(pieces))
    return "".join(output)
