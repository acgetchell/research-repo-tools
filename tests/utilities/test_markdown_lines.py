"""Regression coverage for locale-independent Markdown line-length checks."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from research_repo_tools import markdown_lines as check_markdown_lines

CHECKER = Path(check_markdown_lines.__file__)


def test_table_exemption_uses_the_same_read_as_the_length_check(tmp_path, monkeypatch, capsys):
    path = tmp_path / "document.md"
    path.write_bytes(b"p" * 170)
    original = Path.open
    reads = 0

    def open_file(self, *args, **kwargs):
        nonlocal reads
        if self == path:
            reads += 1
            if reads > 1:
                raise AssertionError("table exemption reread the file")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    assert check_markdown_lines.main([str(path)]) == 1
    assert "line length 170" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("content", "diagnostic"),
    [
        (("a" * 159 + "—\n").encode(), ""),
        (("a" * 159 + "🗺\r\n").encode(), ""),
        (("a" * 159 + "—").encode(), ""),
        (("a" * 160 + "—\n").encode(), ":1: line length 161 exceeds 160"),
        (b"a" * 161, ":1: line length 161 exceeds 160"),
        (b"a" * 159 + b"  \n", ":1: line length 161 exceeds 160"),
        (b"|" + b"a" * 200 + b"\n", ""),
        (b"short\r\n" + b"a" * 161 + b"\r\n", ":2: line length 161 exceeds 160"),
        (b"invalid UTF-8: \xff\n", "decode"),
    ],
    ids=["unicode-limit", "emoji-crlf", "no-final-newline", "unicode-too-long", "ascii-too-long", "trailing-spaces", "table", "line-number", "invalid-utf8"],
)
def test_raw_line_limit_under_c_locale(tmp_path: Path, content: bytes, diagnostic: str) -> None:
    """Count UTF-8 characters under the locale that exposed the Windows failure."""
    markdown = tmp_path / "document with spaces.md"
    markdown.write_bytes(content)
    environment = os.environ.copy()
    environment["LC_ALL"] = "C"
    result = subprocess.run([sys.executable, str(CHECKER), str(markdown)], check=False, capture_output=True, encoding="utf-8", env=environment, timeout=30)
    assert result.stdout == ""
    if diagnostic:
        assert result.returncode == 1
        assert str(markdown) in result.stderr
        assert diagnostic in result.stderr
        assert "Markdown raw line-length check failed." in result.stderr
    else:
        assert result.returncode == 0
        assert result.stderr == ""
