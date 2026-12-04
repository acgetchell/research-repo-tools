"""Explicit locale-independent TeX dates and reproducible UTC epochs."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

from research_repo_tools.text_lines import _physical_lines

__all__ = ["PaperDate", "parse_source_date", "read_source_date"]

_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")
_DATE = re.compile(r"([A-Z][a-z]+) ([1-9]|[12][0-9]|3[01]), ([0-9]{4})")
_DATE_COMMAND = re.compile(r"(?<!\\)(?:\\\\)*\\date(?![A-Za-z])")
_DATE_ARGUMENT = re.compile(r"\s*\{([^{}]*)\}")


@dataclass(frozen=True, slots=True)
class PaperDate:
    """An English TeX date and its matching timezone-aware midnight UTC."""

    raw: str
    instant: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.instant, datetime) or self.instant.tzinfo is None or self.instant.utcoffset() != UTC.utcoffset(None):
            raise ValueError("paper date must be timezone-aware UTC")
        if any((self.instant.hour, self.instant.minute, self.instant.second, self.instant.microsecond)):
            raise ValueError("paper date must be UTC midnight")
        expected = f"{_MONTHS[self.instant.month - 1]} {self.instant.day}, {self.instant.year:04d}"
        if self.raw != expected:
            raise ValueError("paper date raw text and UTC instant disagree")

    @classmethod
    def from_raw(cls, raw: str) -> Self:
        """Parse a calendar date with an English month name at midnight UTC."""
        match = _DATE.fullmatch(raw)
        if match is None or match[1] not in _MONTHS:
            raise ValueError(f"paper date must use 'Month day, year' with an English month: {raw!r}")
        try:
            return cls(raw, datetime(int(match[3]), _MONTHS.index(match[1]) + 1, int(match[2]), tzinfo=UTC))
        except ValueError as error:
            raise ValueError(f"invalid paper calendar date: {raw!r}") from error

    @property
    def source_date_epoch(self) -> int:
        """Return the paper date as whole seconds since the Unix epoch at midnight UTC."""
        # Arithmetic avoids platform time_t limits for dates before 1970.
        return (self.instant - datetime(1970, 1, 1, tzinfo=UTC)).days * 86400


def _uncomment(line: str) -> str:
    backslashes = 0
    for index, character in enumerate(line):
        if character == "%" and backslashes % 2 == 0:
            return line[:index]
        backslashes = backslashes + 1 if character == "\\" else 0
    return line


def parse_source_date(source: str) -> PaperDate:
    """Require one explicit uncommented date; this is not a general TeX parser."""
    source = "\n".join(_uncomment(line) for line in _physical_lines(source))
    commands = list(_DATE_COMMAND.finditer(source))
    if len(commands) != 1 or (argument := _DATE_ARGUMENT.match(source, commands[0].end())) is None:
        raise ValueError(r"paper source must declare exactly one explicit \date{Month day, year}")
    return PaperDate.from_raw(argument[1])


def read_source_date(path: Path) -> PaperDate:
    """Read a UTF-8 paper source date and include the filename in parse or read errors."""
    try:
        return parse_source_date(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise ValueError(f"{path}: failed to read paper source date: {error}") from error
