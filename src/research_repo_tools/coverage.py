#!/usr/bin/env python3
"""Summarize Cobertura reports from Python or native coverage tools.

The default report is coverage/cobertura.xml. Print files with coverable lines,
sorted by ascending coverage percentage, with optional path-prefix filtering.
Use the shared CLI's ``coverage report`` command from the consumer root.
"""

import argparse
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from operator import attrgetter
from pathlib import Path, PurePath, PurePosixPath
lazy from xml.etree import ElementTree as ET

from research_repo_tools._diagnostics import CommandParser, workflow_diagnostic

DEFAULT_REPORT = Path("coverage/cobertura.xml")


def _relative_path(path: Path, root: PurePath | None) -> Path:
    return path.relative_to(root) if root is not None and path.is_relative_to(root) else path


@dataclass(frozen=True)
class CoverageEntry:
    """Covered and coverable line counts for a file, with coverage expressed as a percentage."""

    coverage: float
    coverable: int
    covered: int
    path: Path

    def format(self, relative_to: PurePath | None = None) -> str:
        """Render report paths with forward slashes on every platform."""
        display_path = self.relative_path(relative_to)
        return f"{self.coverage:6.2f}%  {display_path.as_posix()}"

    def relative_path(self, relative_to: PurePath | None) -> Path:
        """Return a path relative to the requested directory when it contains the entry."""
        return _relative_path(self.path, relative_to)


def add_report_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the same coverage options on both entry points."""
    parser.add_argument("--descending", action="store_true", help="Sort by highest coverage first.")
    parser.add_argument("--limit", type=int, help="Limit output to the first N entries.")
    parser.add_argument("--prefix", default="", help="Select a relative file or directory. An empty prefix includes all files.")
    parser.add_argument(
        "--report",
        type=Path,
        default=DEFAULT_REPORT,
        help="Path to Cobertura XML report (default: %(default)s).",
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse standalone coverage options."""
    parser = CommandParser(description="Summarize Cobertura XML coverage report.")
    add_report_arguments(parser)
    return parser.parse_args(argv)


def load_report(report_path: Path) -> ET.Element:
    """Load Cobertura XML or raise ValueError with the missing or malformed report's path."""
    if not report_path.is_file():
        raise ValueError(f"Coverage report not found: {report_path}")

    try:
        root = ET.parse(report_path).getroot()  # noqa: S314 - local cargo-llvm-cov report.
    except (ET.ParseError, LookupError, ValueError) as exc:
        raise ValueError(f"Coverage report must be valid XML: {report_path}: {exc}") from exc
    if root.tag != "coverage":
        raise ValueError(f"Coverage report must have a Cobertura coverage root: {report_path}")
    return root


def coverage_entries(root: ET.Element, *, relative_to: PurePath | None = None) -> Iterable[CoverageEntry]:
    """Yield one entry per coverable file in path order, counting each source line once.

    Absolute paths under relative_to merge with their relative spellings.
    """
    # Report paths can come from a case-sensitive checkout on a different host.
    files: dict[str, dict[int, bool]] = {}
    for index, class_element in enumerate(root.iter("class"), start=1):
        raw_path = class_element.get("filename", "")
        if not raw_path.strip():
            raise ValueError(f"Coverage report class {index} needs a nonempty filename")

        lines = class_element.findall("./lines/line")
        if not lines:
            continue

        path = _relative_path(Path(raw_path.replace("\\", "/")), relative_to)
        observed = files.setdefault(path.as_posix(), {})
        for line in lines:
            number = _count(line, "number", raw_path, minimum=1)
            hits = _count(line, "hits", f"{raw_path}:{number}", minimum=0)
            observed[number] = hits > 0 or observed.get(number, False)
    for path, observed in sorted(files.items()):
        coverable = len(observed)
        covered = sum(observed.values())
        coverage = (covered / coverable) * 100
        yield CoverageEntry(coverage=coverage, coverable=coverable, covered=covered, path=Path(path))


def _count(line: ET.Element, field: str, location: str, *, minimum: int) -> int:
    """Require decimal counts without accepting Python signs, whitespace or underscores."""
    raw = line.get(field, "")
    if raw.isascii() and raw.isdecimal() and (value := int(raw)) >= minimum:
        return value
    raise ValueError(f"Coverage report has invalid line {field} for {location}: {raw!r}")


def filter_entries(entries: Iterable[CoverageEntry], prefix: str, relative_to: PurePath | None = None) -> list[CoverageEntry]:
    """Match whole path components case-sensitively, optionally relative to a repository root."""
    if not prefix:
        return list(entries)
    prefix_path = PurePosixPath(prefix.replace("\\", "/"))
    return [entry for entry in entries if PurePosixPath(entry.relative_path(relative_to).as_posix()).is_relative_to(prefix_path)]


def main(argv: list[str] | None = None, *, root: Path | None = None) -> int:
    """Execute the standalone coverage command."""
    return run_report(parse_args(argv), root=root or Path.cwd())


def run_report(args: argparse.Namespace, *, root: Path) -> int:
    """Read, aggregate and filter the entire report before emitting any lines."""
    if args.limit is not None and args.limit < 1:
        raise ValueError("coverage limit must be a positive integer")
    data = load_report(root / args.report)
    filtered = filter_entries(coverage_entries(data, relative_to=root.resolve()), args.prefix)

    if not filtered:
        prefix_message = f" with prefix '{args.prefix}'" if args.prefix else ""
        print(f"No coverable files found{prefix_message}.")
        return 0

    # The stable sort preserves path order for ties in either direction.
    filtered.sort(key=attrgetter("coverage"), reverse=args.descending)
    for entry in filtered[: args.limit]:
        print(entry.format())
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as error:
        print(f"coverage report: {workflow_diagnostic(str(error))}", file=sys.stderr)
        raise SystemExit(1) from None
