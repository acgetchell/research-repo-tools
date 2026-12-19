"""Public Git inspection contracts, also run from installed wheel and sdist."""

import hashlib
import os
import shlex
import struct
import subprocess
import sys
import tempfile
from functools import partial
from pathlib import Path

import pytest

from research_repo_tools.git_inspect import git_diff_paths_bytes, git_status_bytes
from research_repo_tools.measurement import resolve_revision
from research_repo_tools.publication import GitCheck, plan_publication, verify_tagged_files
from research_repo_tools.release_tags import resolve_semver_tag
from research_repo_tools.source_exports import capture_source
from tests.doubles import Recorder, raises, returns, substitute, temporary_mapping
from tests.fixture_environment import git_environment
from tests.fixtures import fixture_git, fixture_git_text
from tests.fixtures.publication import DOCUMENT, MARKERS


class TestInspectionBoundary:
    def test_invalid_arguments_fail_before_launch(self, subtests) -> None:
        with substitute("subprocess.run", raises(AssertionError("must not launch"))):
            for query in (git_status_bytes, git_diff_paths_bytes):
                for paths in ("file", b"file", [Path("file")]):
                    with subtests.test(query=query, paths=paths), pytest.raises(TypeError):
                        query(paths=paths)  # ty: ignore[invalid-argument-type] -- malformed public boundary input
                for paths in ([""], ["nul\0path"]):
                    with subtests.test(query=query, paths=paths), pytest.raises(ValueError):
                        query(paths=paths)
                for timeout in (0, -1, float("inf"), float("nan"), None):
                    with subtests.test(query=query, timeout=timeout), pytest.raises(ValueError):
                        query(timeout=timeout)  # ty: ignore[invalid-argument-type] -- bounded inspection rejects None
            for base in ("", "HEAD\0", 1):
                with pytest.raises(ValueError):
                    git_diff_paths_bytes(base=base)  # ty: ignore[invalid-argument-type] -- malformed public boundary input
            with pytest.raises(TypeError):
                git_diff_paths_bytes(cached="yes")  # ty: ignore[invalid-argument-type] -- malformed public boundary input

    def test_environment_overrides_and_difference_exit_do_not_change_byte_transport(self) -> None:
        environment = {
            "PATH": os.environ.get("PATH", os.defpath),
            "GIT_GLOB_PATHSPECS": "1",
            "GIT_NOGLOB_PATHSPECS": "1",
            "GIT_LITERAL_PATHSPECS": "0",
            "GIT_ICASE_PATHSPECS": "1",
            "GIT_OPTIONAL_LOCKS": "1",
            "GIT_INDEX_FILE": "selected-index",
        }
        before = dict(environment)
        output = b"literal\xff\r\n\0"
        result = subprocess.CompletedProcess(["git"], 1, b"-\t-\t" + output, b"warning\xff\r\n")
        with substitute("research_repo_tools.git_inspect.run_git_bytes", Recorder(returns(result))) as execute:
            selected = git_diff_paths_bytes(paths=["--output=literal"], env=environment, timeout=7)
        arguments = execute.calls[-1].args[0]
        supplied = execute.calls[-1].kwargs["env"]
        assert environment == before
        assert "HOME" not in supplied
        for key in ("GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"):
            assert key not in supplied
        assert supplied["GIT_INDEX_FILE"] == "selected-index"
        assert "--no-optional-locks" in arguments
        assert "diff.autoRefreshIndex=false" in arguments
        assert "core.fsmonitor=false" in arguments
        assert arguments[-2:] == ["--", "--output=literal"]
        assert execute.calls[-1].kwargs["timeout"] == 7
        assert selected.returncode == 1
        assert selected.stdout == output
        assert selected.stderr == b"warning\xff\r\n"

    def test_stat_only_exit_and_malformed_numstat_are_not_silent_differences(self) -> None:
        result = subprocess.CompletedProcess(["git"], 1, b"", b"")
        with substitute("research_repo_tools.git_inspect.run_git_bytes", returns(result)):
            selected = git_diff_paths_bytes()
        assert (selected.returncode, selected.stdout) == (0, b"")
        for output in (b"malformed\0", b"0\t0\t\0"):
            result = subprocess.CompletedProcess(["git"], 0, output, b"")
            with substitute("research_repo_tools.git_inspect.run_git_bytes", returns(result)), pytest.raises(ValueError, match="numstat"):
                git_diff_paths_bytes()

    def test_fatal_results_and_timeouts_keep_original_diagnostics(self, subtests) -> None:
        for query in (git_status_bytes, git_diff_paths_bytes):
            codes = (1, 128, -9) if query is git_status_bytes else (2, 128, -9)
            for code in codes:
                result = subprocess.CompletedProcess(["git", "query"], code, b"partial\xff", b"fatal\xff\r\n")
                with (
                    subtests.test(query=query, code=code),
                    substitute("research_repo_tools.git_inspect.run_git_bytes", returns(result)),
                    pytest.raises(subprocess.CalledProcessError) as raised,
                ):
                    query()
                assert (raised.value.returncode, raised.value.stdout, raised.value.stderr) == (code, result.stdout, result.stderr)
            error = subprocess.TimeoutExpired(["git", "query"], 7, output=b"partial\xff", stderr=b"waiting\r\n")
            with substitute("research_repo_tools.git_inspect.run_git_bytes", raises(error)), pytest.raises(subprocess.TimeoutExpired) as raised:
                query(timeout=7)
            assert raised.value is error


class TestGitInspection:
    @pytest.fixture(autouse=True)
    def prepare_git_inspection(self, resources, git_mutations_allowed) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="git-inspection-")
        resources.callback(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "consumer café"
        self.root.mkdir()
        self.env = git_environment()
        self.git = partial(fixture_git, self.root)
        self.git("init", "--quiet", "--object-format=sha1", "--template=")
        for key, value in {
            "core.trustctime": "false",
            "core.checkstat": "minimal",
            "core.fsmonitor": "false",
            "core.untrackedCache": "false",
            "index.version": "2",
        }.items():
            self.git("config", key, value)
        self.index = self.root / ".git/index"

    def commit(self) -> None:
        self.git("add", "--all")
        self.git("commit", "--quiet", "-m", "Fixture")

    def snapshot(self) -> tuple[bytes, bytes]:
        return self.index.read_bytes(), self.git("ls-files", "--stage", "-z")

    def test_local_tag_resolution(self) -> None:
        tag = "v1.2.3-rc.1+build.007"
        evidence = self.root / "evidence"
        evidence.write_bytes(b"archive")
        self.commit()
        archived = fixture_git_text(self.root, "rev-parse", "HEAD")
        self.git("tag", "-a", tag, "-m", "annotated")
        self.git("tag", "v1.2.3-rc.1")
        evidence.write_bytes(b"current")
        self.commit()
        current = fixture_git_text(self.root, "rev-parse", "HEAD")
        self.git("branch", tag)
        self.git("tag", "v1.2.3")
        self.git("tag", "v1.2.3+build.1")
        self.git("tag", "v1.2.4", "HEAD^{tree}")
        # Even a branch named like a qualified ref must not stand in for a missing tag.
        self.git("branch", "refs/tags/v1.2.5")
        assert fixture_git_text(self.root, "rev-parse", f"refs/heads/{tag}") == current != archived
        assert self.git("cat-file", "-t", f"refs/tags/{tag}").strip() == b"tag"
        assert self.git("cat-file", "-t", "refs/tags/v1.2.4").strip() == b"tree"

        before = self.snapshot()
        assert resolve_semver_tag(self.root, tag) == archived
        assert resolve_semver_tag(self.root, "v1.2.3-rc.1") == archived
        assert resolve_semver_tag(self.root, "v1.2.3+build.1") == current
        assert resolve_semver_tag(self.root, "v1.2.3") == current
        assert resolve_revision(self.root, "v1.2.3") == resolve_revision(self.root, "HEAD") == current
        assert capture_source(self.root, "v1.2.3").revision == current
        assert capture_source(self.root, archived).revision == archived
        with pytest.raises(ValueError, match="canonical stable tag"):
            capture_source(self.root, tag)
        assert verify_tagged_files(self.root, "v1.2.3", {"evidence": b"current"}) == current
        with pytest.raises(subprocess.CalledProcessError):
            resolve_semver_tag(self.root, "v1.2.4")
        with pytest.raises(subprocess.CalledProcessError):
            resolve_semver_tag(self.root, "v1.2.5")
        with pytest.raises(ValueError, match="existing local tag"):
            verify_tagged_files(self.root, "v1.2.5", {"evidence": b"current"})
        assert self.snapshot() == before

    def test_inherited_repository_cannot_redirect_tag_checks(self, tmp_path, subtests):
        tag = "v1.2.3-rc.1+build.007"
        (self.root / "README.md").write_bytes(DOCUMENT)
        (self.root / "evidence").write_bytes(b"retained")
        self.commit()
        self.git("tag", tag)
        self.git("tag", "v1.2.3")
        expected = fixture_git_text(self.root, "rev-parse", "HEAD")
        fixture_git(tmp_path, "init")
        fixture_git(tmp_path, "commit", "--allow-empty", "-m", "unrelated")
        fixture_git(tmp_path, "tag", tag)
        unrelated = fixture_git_text(tmp_path, "rev-parse", "HEAD")
        assert unrelated != expected
        with temporary_mapping(os.environ, {"GIT_DIR": str(tmp_path / ".git")}):
            assert fixture_git_text(self.root, "rev-parse", tag, env=os.environ) == unrelated
            with subtests.test("historical evidence"):
                assert resolve_semver_tag(self.root, tag) == expected
            with subtests.test("stable measurement"):
                assert resolve_revision(self.root, "HEAD") == expected
            with subtests.test("existing tag cannot bypass publication checks"), pytest.raises(ValueError, match="recorded source revision"):
                check = GitCheck("v1.2.3", revision=unrelated, allow_missing=True)
                plan_publication(self.root, "README.md", MARKERS, "verified", inputs={"evidence": b"retained"}, git_checks=(check,))

    def test_stale_and_racy_metadata_preserve_index_and_select_content_changes(self, subtests) -> None:
        names = ("clean.txt", "deleted.txt", "partial.txt", "racy.txt", "staged.txt", "unstaged.txt")
        stamp = 946_684_800_000_000_000
        for name in names:
            path = self.root / name
            path.write_bytes(b"base\n")
            os.utime(path, ns=(stamp, stamp))
        self.commit()
        for name in ("partial.txt", "staged.txt"):
            (self.root / name).write_bytes(b"staged\n")
        self.git("add", "partial.txt", "staged.txt")
        (self.root / "partial.txt").write_bytes(b"worktree\n")
        (self.root / "unstaged.txt").write_bytes(b"unstaged\n")
        (self.root / "deleted.txt").unlink()
        (self.root / "new.txt").write_bytes(b"untracked\n")
        # Verify serialized v2 metadata, then force a stat-only discrepancy and
        # a same-size, same-mtime edit in the index's racy timestamp window.
        data = self.index.read_bytes()
        assert struct.unpack("!4sII", data[:12]) == (b"DIRC", 2, len(names))
        assert hashlib.sha1(data[:-20]).digest() == data[-20:]
        cursor = 12
        cached = {}
        for _ in names:
            start = cursor
            metadata = struct.unpack("!10I", data[cursor : cursor + 40])
            end = data.index(b"\0", cursor + 62)
            cached[os.fsdecode(data[cursor + 62 : end])] = metadata
            cursor = start + ((end - start + 8) // 8) * 8
        for name in ("clean.txt", "racy.txt"):
            assert cached[name][2:4] == (stamp // 1_000_000_000, 0)
            assert cached[name][9] == 5
        os.utime(self.root / "clean.txt", ns=(stamp + 2_000_000_000, stamp + 2_000_000_000))
        (self.root / "racy.txt").write_bytes(b"edit\n")
        os.utime(self.root / "racy.txt", ns=(stamp, stamp))
        os.utime(self.index, ns=(stamp, stamp))
        assert (self.root / "racy.txt").stat().st_mtime_ns == self.index.stat().st_mtime_ns
        assert (self.root / "clean.txt").stat().st_mtime_ns != stamp
        before = self.snapshot()
        queries = (
            (None, False, {"deleted.txt", "partial.txt", "racy.txt", "unstaged.txt"}),
            (None, True, {"partial.txt", "staged.txt"}),
            ("HEAD", False, {"deleted.txt", "partial.txt", "racy.txt", "staged.txt", "unstaged.txt"}),
            ("HEAD", True, {"partial.txt", "staged.txt"}),
        )
        for base, cached, expected in queries:
            with subtests.test(base=base, cached=cached):
                result = git_diff_paths_bytes(self.root, env=self.env, base=base, cached=cached)
                assert result.returncode == 1
                assert {os.fsdecode(path) for path in result.stdout.split(b"\0") if path} == expected
                assert self.snapshot() == before
        status = git_status_bytes(self.root, env=self.env)
        assert status.returncode == 0
        assert set(status.stdout.split(b"\0")) - {b""} == {
            b" D deleted.txt",
            b"MM partial.txt",
            b" M racy.txt",
            b"M  staged.txt",
            b" M unstaged.txt",
            b"?? new.txt",
        }
        assert self.snapshot() == before
        # The clean selection must not inherit diff's stat-only false positives.
        clean = git_diff_paths_bytes(self.root, paths=["clean.txt"], env=self.env)
        assert (clean.returncode, clean.stdout) == (0, b"")
        assert git_status_bytes(self.root, paths=["clean.txt"], env=self.env).stdout == b""
        assert self.snapshot() == before

    def test_literal_paths_nested_cwd_and_config_overrides(self, subtests) -> None:
        names = ("-dash.txt", "[literal].txt", "l.txt", "space café.txt", "nested/tracked.txt", "old.txt")
        (self.root / "nested").mkdir()
        for name in names:
            (self.root / name).write_bytes(b"old\r\n\xff")
        self.commit()
        for name in names[:-1]:
            (self.root / name).write_bytes(b"new\r\n\xff")
        (self.root / "old.txt").rename(self.root / "renamed.txt")
        self.git("add", "--all")
        self.git("config", "diff.relative", "true")
        self.git("config", "diff.autoRefreshIndex", "true")
        self.git("config", "diff.renames", "true")
        self.git("config", "status.renames", "true")
        env = {**self.env, "GIT_OPTIONAL_LOCKS": "1", "GIT_GLOB_PATHSPECS": "1", "GIT_ICASE_PATHSPECS": "1"}
        before = self.snapshot()
        for name in names[:-1]:
            with subtests.test(name=name):
                expected = os.fsencode(name) + b"\0"
                assert git_diff_paths_bytes(self.root, paths=[name], cached=True, env=env).stdout == expected
                assert git_status_bytes(self.root, paths=[name], env=env).stdout == b"M  " + expected
        nested = self.root / "nested"
        assert git_diff_paths_bytes(nested, paths=["tracked.txt"], cached=True, env=env).stdout == b"nested/tracked.txt\0"
        assert git_status_bytes(nested, paths=["tracked.txt"], env=env).stdout == b"M  nested/tracked.txt\0"
        assert git_diff_paths_bytes(self.root, paths=["old.txt", "renamed.txt"], cached=True, env=env).stdout == b"old.txt\0renamed.txt\0"
        assert git_status_bytes(self.root, paths=["old.txt", "renamed.txt"], env=env).stdout == b"D  old.txt\0A  renamed.txt\0"
        assert self.snapshot() == before

    def test_unborn_index_alternate_index_and_fatal_revision(self, subtests) -> None:
        (self.root / "first.txt").write_bytes(b"first\n")
        self.git("add", "first.txt")
        original = self.snapshot()
        alternate = self.root / ".git/alternate-index"
        alternate.write_bytes(original[0])
        (self.root / "second.txt").write_bytes(b"second\n")
        self.git("add", "second.txt")
        before = self.snapshot()
        env = {**self.env, "GIT_INDEX_FILE": str(alternate)}
        assert git_diff_paths_bytes(self.root, cached=True, env=env).stdout == b"first.txt\0"
        assert git_status_bytes(self.root, env=env).stdout == b"A  first.txt\0?? second.txt\0"
        for base in ("absent-revision", "--output=must-not-exist"):
            with subtests.test(base=base), pytest.raises(subprocess.CalledProcessError) as raised:
                git_diff_paths_bytes(self.root, base=base, env=env)
            assert raised.value.returncode != 1
            assert b"fatal:" in raised.value.stderr
        assert not (self.root / "must-not-exist").exists()
        assert alternate.read_bytes() == original[0]
        assert self.snapshot() == before

    def test_byte_paths_empty_files_and_mode_changes(self) -> None:
        names = ["binary.txt", "mode.txt"]
        if os.name != "nt":
            # These names cannot be represented by the Windows filesystem.
            names.extend(["tab\tname", "line\nname"])
        if sys.platform.startswith("linux"):
            # macOS and Windows filesystems require representable Unicode names.
            names.append(os.fsdecode(b"byte-\xff"))
        for name in names:
            (self.root / name).write_bytes(b"before\0\xff\r\n")
        self.commit()
        for name in names:
            if name != "mode.txt":
                (self.root / name).write_bytes(b"after\0\xff\r\n")
        (self.root / "empty.txt").write_bytes(b"")
        self.git("add", "--all")
        self.git("update-index", "--chmod=+x", "mode.txt")
        before = self.snapshot()
        result = git_diff_paths_bytes(self.root, cached=True, env=self.env)
        assert result.returncode == 1
        assert set(result.stdout.split(b"\0")) == {b"", b"empty.txt", *(os.fsencode(name) for name in names)}
        assert self.snapshot() == before

    def test_clean_filters_apply_but_external_diff_and_textconv_do_not_run(self) -> None:
        script = self.root / "filter.py"
        script.write_text(
            "import pathlib,sys\n"
            "if len(sys.argv) > 1:\n"
            "    pathlib.Path('unexpected-helper').write_bytes(b'ran')\n"
            "    sys.exit(97)\n"
            "sys.stdout.buffer.write(sys.stdin.buffer.read().removeprefix(b'WORK:'))\n",
            encoding="utf-8",
            newline="\n",
        )
        command = f"{shlex.quote(Path(sys.executable).as_posix())} {shlex.quote(script.as_posix())}"
        self.git("config", "filter.fixture.clean", command)
        self.git("config", "filter.fixture.required", "true")
        (self.root / ".gitattributes").write_bytes(b"data.txt filter=fixture diff=fixture -text\n")
        (self.root / "data.txt").write_bytes(b"same\r\n\xff")
        self.commit()
        self.git("config", "diff.external", command + " external")
        self.git("config", "diff.fixture.command", command + " external")
        self.git("config", "diff.fixture.textconv", command + " textconv")
        (self.root / "data.txt").write_bytes(b"WORK:same\r\n\xff")
        before = self.snapshot()
        result = git_diff_paths_bytes(self.root, paths=["data.txt"], env=self.env)
        assert (result.returncode, result.stdout) == (0, b"")
        # Native status short-circuits on the size discrepancy, whereas numstat
        # compares the filtered bytes. Preserve both native status and accurate
        # diff selection rather than treating their contracts as identical.
        native_status = self.git("--no-optional-locks", "status", "--porcelain=v1", "-z", "--", "data.txt")
        assert native_status == b" M data.txt\0"
        assert git_status_bytes(self.root, paths=["data.txt"], env=self.env).stdout == native_status
        assert self.snapshot() == before
        (self.root / "data.txt").write_bytes(b"WORK:different\r\n\xff")
        assert git_diff_paths_bytes(self.root, paths=["data.txt"], env=self.env).stdout == b"data.txt\0"
        assert not (self.root / "unexpected-helper").exists()
        assert self.snapshot() == before
