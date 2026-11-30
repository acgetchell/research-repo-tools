"""Read-only raw UTF-8 line limits, without renderer-specific exemptions."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import override

lazy from research_repo_tools.selection import select_files

__all__ = ["LineCheck", "LineViolation", "check_lines", "inspect_lines"]


def _physical_lines(text: str) -> list[str]:
    """Strip CR, LF and CRLF endings while preserving Unicode separators inside lines."""
    return [line.removesuffix("\n") for line in StringIO(text, newline=None)]


def _source_column(line: str, byte_offset: int) -> int:
    """Convert a Python AST's zero-based UTF-8 offset to a one-based character column."""
    return len(line.encode("utf-8")[:byte_offset].decode("utf-8")) + 1


@dataclass(frozen=True, slots=True)
class LineViolation:
    """A physical line whose Unicode code point count exceeds the configured limit."""

    path: str
    line: int
    length: int
    limit: int

    @override
    def __str__(self) -> str:
        return f"{self.path}:{self.line}: line length {self.length} exceeds {self.limit}"


@dataclass(frozen=True, slots=True)
class LineCheck:
    """The number of inspected files and the individual lines that exceeded the limit."""

    files: int
    violations: tuple[LineViolation, ...]


def inspect_lines(path: Path, *, limit: int, label: str | None = None) -> tuple[LineViolation, ...]:
    """Count Unicode code points on every physical line; exclude CR/LF endings.

    Tabs, trailing spaces, combining marks, fences, tables and URLs all count.
    Universal newline reading recognizes LF, CRLF and CR, without treating
    Unicode separators as newlines. Decode/read failures raise, never pass.
    """
    return tuple(violation for _, violation in _overlong_lines(path, limit=limit, label=label))


def _overlong_lines(path: Path, *, limit: int, label: str | None = None) -> Iterator[tuple[str, LineViolation]]:
    """Yield each violation with the exact text measured in the same read."""
    if type(limit) is not int or limit <= 0:
        raise ValueError("raw line limit must be a positive integer")
    try:
        with path.open(encoding="utf-8", newline=None) as source:
            for number, line in enumerate(source, 1):
                length = len(line.removesuffix("\n"))
                if length > limit:
                    yield line, LineViolation(label or str(path), number, length, limit)
    except (OSError, UnicodeError) as error:
        raise ValueError(f"{label or path}: failed to read UTF-8 text: {error}") from error


def check_lines(root: Path, *, limit: int, include: Sequence[str] = (), exclude: Sequence[str] = ()) -> LineCheck:
    """Check a complete shared fail-closed Git selection without writing files."""
    if type(limit) is not int or limit <= 0:
        raise ValueError("raw line limit must be a positive integer")
    names = select_files(root, include=include, exclude=exclude)
    failures = tuple(violation for name in names for violation in inspect_lines(root / name, limit=limit, label=name))
    return LineCheck(len(names), failures)
