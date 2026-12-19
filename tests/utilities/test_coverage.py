"""Cobertura XML loading diagnostics."""

from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

import pytest

from research_repo_tools.coverage import coverage_entries, load_report

if TYPE_CHECKING:
    from pathlib import Path


def test_load_report_parse_error_includes_xml_diagnostic(tmp_path: Path) -> None:
    report = tmp_path / "cobertura.xml"
    report.write_text("<coverage></broken>", encoding="utf-8", newline="\n")
    with pytest.raises(ValueError) as exc_info:
        load_report(report)
    message = str(exc_info.value)
    assert str(report) in message
    assert "mismatched tag" in message
    assert "line 1" in message


def test_coverage_entries_reports_malformed_hit_counts() -> None:
    root = ET.fromstring(
        '<coverage><packages><package><classes><class filename="src/lib.rs"><lines>'
        '<line number="7" hits="NaN"/></lines></class></classes></package></packages></coverage>'
    )
    with pytest.raises(ValueError) as exc_info:
        list(coverage_entries(root))
    message = str(exc_info.value)
    assert "src/lib.rs:7" in message
    assert "NaN" in message
