"""Public raw-line contracts, also run from isolated installed distributions."""

import contextlib
import io
import subprocess
import tempfile
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest

from research_repo_tools import config, selection
from research_repo_tools.cli import main
from research_repo_tools.text_lines import check_lines, inspect_lines
from tests.doubles import attribute, raises, returns
from tests.fixtures import fixture_git


class TestRawLines:
    @pytest.fixture(autouse=True)
    def prepare_raw_lines(self, resources) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="raw text café ")
        resources.callback(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "source with spaces.md"

    def inventory(self, names: bytes):
        return attribute(selection, "run_git_bytes", returns(subprocess.CompletedProcess([], 0, names, b"")))

    def test_deleted_child_is_omitted_when_a_file_replaces_its_directory(self) -> None:
        (self.root / "pkg").write_bytes(b"replacement")
        self.source.write_bytes(b"retained")
        with self.inventory(b"pkg/check.py\0pkg\0source with spaces.md\0"):
            assert selection.select_files(self.root) == ("pkg", self.source.name)

    def test_inaccessible_tracked_file_is_not_treated_as_deleted(self, monkeypatch) -> None:
        self.source.write_bytes(b"too long")
        target = self.source.resolve(strict=True)
        original = Path.stat

        def stat(path, *, follow_symlinks=True):
            if path == target:
                raise PermissionError("cannot inspect tracked file")
            return original(path, follow_symlinks=follow_symlinks)

        monkeypatch.setattr(Path, "stat", stat)
        with self.inventory(b"source with spaces.md\0"), pytest.raises(PermissionError, match="cannot inspect tracked file"):
            check_lines(self.root, limit=4)

    def test_every_raw_line_and_unicode_count_without_final_newline(self) -> None:
        payload = "é🗺\r\n```\r\n12345\r\n```\r\n|abc|\r\nhttps://x\r\na\u2028b\r\ne\u0301 \tX".encode("utf-8")
        self.source.write_bytes(payload)
        with self.inventory(b"source with spaces.md\0"):
            result = check_lines(self.root, limit=4, include=("*.md",))
        assert result.files == 1
        assert [(item.line, item.length) for item in result.violations] == [(3, 5), (5, 5), (6, 9), (8, 5)]
        assert str(result.violations[0]) == "source with spaces.md:3: line length 5 exceeds 4"
        assert self.source.read_bytes() == payload

    def test_empty_selection_and_invalid_limits(self, subtests) -> None:
        with self.inventory(b""):
            assert check_lines(self.root, limit=1).violations == ()
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                assert main(["--root", str(self.root), "files", "check-lines", "--limit", "1"]) == 0
            assert output.getvalue() == "No matching files.\n"
        for limit in (0, -1, True, 1.2):
            with subtests.test(limit=limit), pytest.raises(ValueError, match="positive integer"):
                check_lines(self.root, limit=cast(Any, limit))

    def test_configuration_override_and_violation_status(self, subtests) -> None:
        self.source.write_bytes(b"12345\n67890")
        manifest = self.root / "pyproject.toml"
        manifest.write_text('[tool.research-repo-tools.text]\nline-limit=4\ninclude=["*.md"]\nexclude=["history/**"]\n', encoding="utf-8", newline="\n")
        original = manifest.read_bytes(), self.source.read_bytes()
        error = io.StringIO()
        with self.inventory(b"source with spaces.md\0"), contextlib.redirect_stderr(error):
            assert main(["--root", str(self.root), "files", "check-lines"]) == 1
            assert main(["--root", str(self.root), "files", "check-lines", "--limit", "5"]) == 0
        assert error.getvalue().splitlines() == ["source with spaces.md:1: line length 5 exceeds 4", "source with spaces.md:2: line length 5 exceeds 4"]
        assert (manifest.read_bytes(), self.source.read_bytes()) == original
        for data in ({"line-limit": True}, {"include": "*.md"}, {"unknown": 1}, {"line-limit": 0}):
            with subtests.test(data=data), pytest.raises(ValueError):
                config.parse({"text": data}, root=self.root)

    def test_discovery_and_decode_fail_closed(self) -> None:
        with attribute(selection, "run_git_bytes", raises(subprocess.CalledProcessError(8, ["git"]))):
            with pytest.raises(subprocess.CalledProcessError):
                check_lines(self.root, limit=10)
        for inventory in (b"unterminated", b"../escape\0"):
            with self.inventory(inventory), pytest.raises(ValueError):
                check_lines(self.root, limit=10)
        self.source.write_bytes(b"bad\xff")
        with self.inventory(b"source with spaces.md\0"), pytest.raises(ValueError, match="source with spaces.md.*UTF-8"):
            check_lines(self.root, limit=10)
        with pytest.raises(ValueError, match="UTF-8"):
            inspect_lines(self.root / "missing", limit=10)

    def test_native_git_selection_tracked_new_ignored_and_excluded(self, git_mutations_allowed) -> None:
        git = partial(fixture_git, self.root)
        git("init")
        self.source.write_bytes(b"12345")
        git("add", "--", self.source.name)
        (self.root / "new café.md").write_bytes(b"123456")
        (self.root / "history.md").write_bytes(b"long long long")
        (self.root / ".gitignore").write_bytes(b"ignored.md\n")
        (self.root / "ignored.md").write_bytes(b"long long long")
        before = git("ls-files", "--stage", "-z")
        result = check_lines(self.root, limit=4, include=iter(["*.md"]), exclude=iter(["history.md"]))
        assert result.files == 2
        assert [item.path for item in result.violations] == ["new café.md", self.source.name]
        assert git("ls-files", "--stage", "-z") == before
