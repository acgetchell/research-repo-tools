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
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET

from research_repo_tools._diagnostics import CommandParser, workflow_diagnostic

DEFAULT_REPORT = Path("coverage/cobertura.xml")


@dataclass(frozen=True)
class CoverageEntry:
    """Covered and coverable line counts for a file, with coverage expressed as a percentage."""

    coverage: float
    coverable: int
    covered: int
    path: Path

    def format(self, relative_to: Path | None = None) -> str:
        """Render report paths with forward slashes on every platform."""
        display_path = self.relative_path(relative_to)
        return f"{self.coverage:6.2f}%  {display_path.as_posix()}"

    def relative_path(self, relative_to: Path | None) -> Path:
        """Return a path relative to the requested directory when it contains the entry."""
        if relative_to is None:
            return self.path
        try:
            return self.path.relative_to(relative_to)
        except ValueError:
            return self.path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """
    Parse command-line options for summarizing Cobertura XML coverage data.

    Returns:
        argparse.Namespace: Parsed arguments containing the report path,
            optional path-prefix filter, result limit, and sort order flag.
    """
    parser = CommandParser(description="Summarize Cobertura XML coverage report.")
    parser.add_argument(
        "--report",
        type=Path,
        default=DEFAULT_REPORT,
        help="Path to Cobertura XML report (default: %(default)s).",
    )
    parser.add_argument(
        "--prefix",
        default="",
        help=("Only include files whose (relative) path starts with this prefix. Use empty string to include all."),
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limit output to the N lowest-covered entries.",
    )
    parser.add_argument(
        "--descending",
        action="store_true",
        help="Sort in descending order (default: ascending).",
    )
    return parser.parse_args(argv)


def load_report(report_path: Path) -> ET.Element:
    """
    Load and parse the Cobertura coverage report from disk.

    Args:
        report_path (Path): Path to the Cobertura XML coverage report.

    Returns:
        ET.Element: Parsed XML root describing coverage information.

    Raises:
        ValueError: If the report is missing, malformed, or not Cobertura XML.
    """
    if not report_path.is_file():
        raise ValueError(f"Coverage report not found: {report_path}")

    try:
        root = ET.parse(report_path).getroot()  # noqa: S314 - local cargo-llvm-cov report.
    except (ET.ParseError, LookupError, ValueError) as exc:
        raise ValueError(f"Coverage report must be valid XML: {report_path}: {exc}") from exc
    if root.tag != "coverage":
        raise ValueError(f"Coverage report must have a Cobertura coverage root: {report_path}")
    return root


def coverage_entries(root: ET.Element) -> Iterable[CoverageEntry]:
    """
    Iterate over coverage entries extracted from Cobertura XML data.

    Args:
        root (ET.Element): Parsed Cobertura XML root.

    Yields:
        CoverageEntry: Coverage details for each file with coverable lines.
    """
    # Report paths can come from a case-sensitive checkout on a different host.
    files: dict[str, dict[int, int]] = {}
    for class_element in root.findall(".//class"):
        raw_path = class_element.get("filename")
        if raw_path in (None, ""):
            continue

        lines = class_element.findall("./lines/line")
        if not lines:
            continue

        observed = files.setdefault(Path(raw_path.replace("\\", "/")).as_posix(), {})
        for line in lines:
            hits = _line_hits(line, raw_path)
            raw_number = line.get("number", "")
            if not raw_number.isascii() or not raw_number.isdecimal() or int(raw_number) < 1:
                raise ValueError(f"Coverage report has invalid line number for {raw_path}: {raw_number!r}")
            number = int(raw_number)
            observed[number] = max(observed.get(number, 0), hits)
    for path, observed in sorted(files.items()):
        coverable = len(observed)
        covered = sum(hits > 0 for hits in observed.values())
        coverage = (covered / coverable) * 100
        yield CoverageEntry(coverage=coverage, coverable=coverable, covered=covered, path=Path(path))


def _line_hits(line: ET.Element, raw_path: str) -> int:
    """Return a Cobertura line hit count or fail with file and line context."""
    raw_hits = line.get("hits", "0")
    try:
        value = int(raw_hits)
    except ValueError as exc:
        line_number = line.get("number", "unknown")
        raise ValueError(f"Coverage report has non-integer hits value for {raw_path}:{line_number}: {raw_hits!r}") from exc
    if value < 0:
        raise ValueError(f"Coverage report has negative hits for {raw_path}:{line.get('number', 'unknown')}: {raw_hits!r}")
    return value


def filter_entries(
    entries: Iterable[CoverageEntry],
    prefix: str,
    relative_to: Path,
) -> list[CoverageEntry]:
    """
    Reduce coverage entries to those matching a path prefix relative to the repo root.

    Args:
        entries (Iterable[CoverageEntry]): Coverage entries to filter.
        prefix (str): Path prefix to match against each entry.
        relative_to (Path): Base directory used to compute relative paths.

    Returns:
        List[CoverageEntry]: Entries whose relative paths start with the specified prefix.
    """
    if not prefix:
        return list(entries)
    prefix_path = PurePosixPath(prefix.replace("\\", "/"))
    return [entry for entry in entries if PurePosixPath(entry.relative_path(relative_to).as_posix()).is_relative_to(prefix_path)]


def main(argv: list[str] | None = None, *, root: Path | None = None) -> int:
    """
    Execute the coverage reporting workflow based on CLI arguments.

    This function parses CLI arguments, loads coverage data, filters results,
    and prints formatted output.
    """
    args = parse_args(argv)
    if args.limit is not None and args.limit < 1:
        raise ValueError("coverage limit must be a positive integer")
    data = load_report(args.report)

    repo_root = (root or Path.cwd()).resolve()
    entries = list(coverage_entries(data))
    filtered = filter_entries(entries, args.prefix, repo_root)

    if not filtered:
        prefix_message = f" with prefix '{args.prefix}'" if args.prefix else ""
        print(f"No coverable files found{prefix_message}.")
        return 0

    sorted_entries = sorted(filtered, key=lambda item: (-item.coverage if args.descending else item.coverage, item.path.as_posix()))
    if args.limit is not None:
        sorted_entries = sorted_entries[: args.limit]

    for entry in sorted_entries:
        print(entry.format(relative_to=repo_root))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as error:
        print(f"coverage report: {workflow_diagnostic(str(error))}", file=sys.stderr)
        raise SystemExit(1) from None
