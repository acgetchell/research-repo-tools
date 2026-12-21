"""Consumer contract suite, also copied outside the checkout for wheel/sdist checks.

Only documented package imports are used; filesystem failures are injected at
standard-library boundaries. No pytest dependency is needed in installations.
"""

import hashlib
import io
import os
import shlex
import stat
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path, PureWindowsPath
from types import MappingProxyType
from typing import assert_type

import pytest

from research_repo_tools import cli, coverage_clean
from research_repo_tools.files import RecoveryError, publish_directory, replace_many
from research_repo_tools.process import (
    ExecutableNotFoundError,
    format_exception_diagnostics,
    resolve_executable,
    run_command,
    run_command_bytes,
    run_command_live,
    run_git_bytes,
    run_git_command_with_input,
    run_safe_command,
)
from research_repo_tools.selection import run_selected
from tests.doubles import Recorder, attribute, deny_stat_once, raises, returns, substitute, temporary_mapping
from tests.fixture_environment import git_environment
from tests.fixtures import fixture_git


class ConsumerCase:
    @pytest.fixture(autouse=True)
    def prepare_consumer_case(self, resources) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="public-api-")
        resources.callback(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "consumer café"
        self.root.mkdir()


def test_consumer_paths_accept_text_and_native_paths(tmp_path: Path) -> None:
    from research_repo_tools.config import Config

    settings = Config(root=tmp_path / "consumer")
    relative = Path("output café") / "result.json"
    absolute = tmp_path / relative
    assert settings.path(relative) == settings.path(str(relative)) == settings.root / relative
    assert settings.path(absolute) == settings.path(str(absolute)) == absolute


class TestEnvironmentExport(ConsumerCase):
    def test_export_separates_an_unterminated_existing_assignment(self) -> None:
        target = self.root / "environment"
        target.write_bytes(b"EXISTING=yes")
        with temporary_mapping(os.environ, {"REVIEW_RESULT": "caf\u00e9"}):
            status = cli.main(["--root", str(self.root), "ci", "export", "--file", str(target), "REVIEW_RESULT"])
        assert status == 0
        assert target.read_bytes() == b"EXISTING=yes\nREVIEW_RESULT=caf\xc3\xa9\n"


class TestCoverageReport(ConsumerCase):
    def test_windows_reader_preserves_case_distinct_files_from_a_linux_report(self) -> None:
        from xml.etree import ElementTree

        from research_repo_tools.coverage import coverage_entries, filter_entries

        report = ElementTree.fromstring(
            '<coverage><class filename="src/A.py"><lines><line number="1" hits="0"/></lines></class>'
            '<class filename="src/a.py"><lines><line number="1" hits="1"/></lines></class>'
            '<class filename="C:/consumer/src/a.py"><lines><line number="1" hits="0"/></lines></class></coverage>'
        )
        with substitute("research_repo_tools.coverage.Path", PureWindowsPath):
            entries = list(coverage_entries(report, relative_to=PureWindowsPath("C:/consumer")))
            assert [entry.format() for entry in entries] == ["  0.00%  src/A.py", "100.00%  src/a.py"]
            assert [entry.format() for entry in filter_entries(entries, "src/A.py", self.root)] == ["  0.00%  src/A.py"]

    def test_file_and_directory_prefixes_report_each_source_line_once(self, subtests) -> None:
        (self.root / "coverage.xml").write_bytes(
            b'<coverage><class filename="src/sub/a.py"><lines><line number="1" hits="0"/></lines></class>'
            b'<class filename="./src\\sub/a.py"><lines><line number="1" hits="1"/></lines></class>'
            b'<class filename="src/submarine/a.py"><lines><line number="1" hits="1"/></lines></class></coverage>'
        )
        for prefix in ("src/sub/a.py", "src/sub/", r"src\sub"):
            with subtests.test(prefix=prefix), redirect_stdout(io.StringIO()) as output:
                status = cli.main(["--root", str(self.root), "coverage", "report", "--report", "coverage.xml", "--prefix", prefix])
                assert status == 0
                assert output.getvalue() == "100.00%  src/sub/a.py\n"


class TestCoverageCleanup(ConsumerCase):
    def test_preview_apply_and_idempotence_preserve_latest_reports_and_unknown_files(self) -> None:
        retained = {
            ".coverage": b"latest database",
            "coverage/cobertura.xml": b"latest report\r\n",
            "coverage/index.html": b"current HTML",
            "coverage/failed-unknown/notes.txt": b"user notes",
            "coverage/failed-unknown/.coverage.child": b"keep this whole run",
            "nested/.coverage.child": b"unrelated tree",
        }
        removable = {
            ".coverage.worker.123": b"old shard",
            ".coverage.empty": b"",
            "coverage/failed-retained/.coverage": b"failed database",
            "coverage/failed-retained/.coverage.worker": b"failed shard",
            "coverage/failed-retained/cobertura.xml": b"staged report",
            "coverage/failed-retained/pytest.xml": b"test failure report",
            "coverage/.run-interrupted/.coverage.worker": b"interrupted shard",
        }
        for name, data in retained.items() | removable.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (self.root / "coverage/failed-empty").mkdir()
        plan = coverage_clean.plan_clean(self.root)
        assert plan.size == sum(map(len, removable.values()))
        assert len(plan.removals) == 5
        assert plan.preserved == (self.root / "coverage/failed-unknown",)
        arguments = ["--root", str(self.root), "coverage", "clean"]
        assert cli.main(arguments) == 0
        assert cli.main([*arguments, "--dry-run"]) == 0
        for name, data in retained.items() | removable.items():
            assert (self.root / name).read_bytes() == data
        assert cli.main([*arguments, "--apply"]) == 0
        for name, data in retained.items():
            assert (self.root / name).read_bytes() == data
        for name in removable:
            assert not (self.root / name).exists()
        for name in ("failed-retained", "failed-empty", ".run-interrupted"):
            assert not (self.root / "coverage" / name).exists()
        assert coverage_clean.plan_clean(self.root).removals == ()
        assert cli.main([*arguments, "--apply"]) == 0

    def test_changed_run_refuses_before_any_removal(self) -> None:
        shard = self.root / ".coverage.first"
        shard.write_bytes(b"first")
        run = self.root / "coverage/failed-interrupted"
        run.mkdir(parents=True)
        data = run / ".coverage.child"
        data.write_bytes(b"old")
        plan = coverage_clean.plan_clean(self.root)
        data.write_bytes(b"new data")
        with pytest.raises(ValueError, match="inventory changed"):
            coverage_clean.apply_clean(plan)
        assert shard.read_bytes() == b"first"
        assert data.read_bytes() == b"new data"

    def test_empty_repository_needs_no_toolchain_or_coverage_dependency(self) -> None:
        assert coverage_clean.plan_clean(self.root).removals == ()
        assert cli.main(["--root", str(self.root), "coverage", "clean", "--apply"]) == 0

    def test_late_link_refusal_reports_completed_removals_and_preserves_remaining_files(self, subtests) -> None:
        for kind in ("file", "run-file", "empty-run"):
            with subtests.test(kind=kind):
                root = self.root / kind
                root.mkdir()
                if kind == "file":
                    first, blocked = root / ".coverage.a", root / ".coverage.b"
                elif kind == "run-file":
                    first, blocked = root / "coverage/failed-run/.coverage.a", root / "coverage/failed-run/.coverage.b"
                else:
                    first, blocked = root / "coverage/.run-a", root / "coverage/.run-b"
                first.parent.mkdir(parents=True, exist_ok=True)
                if kind == "empty-run":
                    first.mkdir()
                    blocked.mkdir()
                    retained = blocked / ".coverage.child"
                else:
                    first.write_bytes(b"removed")
                    retained = blocked
                retained.write_bytes(b"retained")
                plan = coverage_clean.plan_clean(root)
                original = Path.is_junction

                def late_junction(path):
                    return (path == blocked and not first.exists()) or original(path)

                with attribute(Path, "is_junction", late_junction), pytest.raises(RuntimeError, match="earlier removals remain applied") as raised:
                    coverage_clean.apply_clean(plan)
                assert isinstance(raised.value.__cause__, ValueError)
                assert not first.exists()
                assert retained.read_bytes() == b"retained"

    def test_link_refusal_after_recheck_before_first_removal_keeps_validation_error(self) -> None:
        shard = self.root / ".coverage.first"
        shard.write_bytes(b"retained")
        plan = coverage_clean.plan_clean(self.root)
        original = Path.is_symlink
        observations = 0

        def late_link(path):
            nonlocal observations
            if path == shard:
                observations += 1
                return observations > 1
            return original(path)

        with attribute(Path, "is_symlink", late_link), pytest.raises(ValueError, match="links or junctions"):
            coverage_clean.apply_clean(plan)
        assert shard.read_bytes() == b"retained"


class TestProcess(ConsumerCase):
    @pytest.mark.parametrize(("status", "check"), [(7, True), (7, False), (0, True)])
    def test_invalid_git_diagnostics_preserve_checked_failure(self, status: int, check: bool) -> None:
        script = r"""import sys
sys.stdout.buffer.write(b"partial\r\n")
sys.stderr.buffer.write(b"failed\xff")
sys.exit(int(sys.argv[1]))
"""
        args = ["-I", "-X", "utf8", "-c", script, str(status)]
        with substitute("research_repo_tools.process.resolve_executable", returns(Path(sys.executable))):
            if check and status:
                with pytest.raises(subprocess.CalledProcessError) as caught:
                    run_git_command_with_input(args, b"", check=check)
                assert caught.value.returncode == status
                assert caught.value.cmd == [sys.executable, *args]
                assert caught.value.stdout == b"partial\r\n"
                assert caught.value.stderr == b"failed\xff"
            else:
                with pytest.raises(UnicodeDecodeError) as error:
                    run_git_command_with_input(args, b"", check=check)
                assert error.value.object == b"failed\xff"

    def test_text_commands_resolve_from_the_child_environment(self) -> None:
        empty = self.root / "empty path"
        empty.mkdir()
        env = {**os.environ, "PATH": str(empty)}
        with pytest.raises(ExecutableNotFoundError):
            run_git_command_with_input(["--version"], b"", cwd=self.root, env=env)
        python = Path(sys.executable)
        with temporary_mapping(os.environ, {"PATH": str(empty)}):
            result = run_safe_command(python.name, ["-I", "-c", "print(42)"], cwd=self.root, env={**env, "PATH": str(python.parent)})
        assert result.stdout == "42\n" and result.stderr == ""

    def test_text_command_reports_only_the_streams_it_captured(self) -> None:
        args = ("-I", "-c", "import sys; print('captured'); print('discarded', file=sys.stderr)")
        captured = run_safe_command(sys.executable, args, cwd=self.root)
        assert_type(captured.stdout, str)
        assert captured.stdout.splitlines() == ["captured"]
        assert captured.stderr.splitlines() == ["discarded"]

        redirected = run_safe_command(sys.executable, args, cwd=self.root, capture_output=False, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert_type(redirected.stdout, str | None)
        assert_type(redirected.stderr, str | None)
        assert redirected.stdout == captured.stdout
        assert redirected.stderr is None

        with substitute("subprocess.run", Recorder()) as child, pytest.raises(TypeError, match="individual arguments"):
            run_safe_command(sys.executable, "--version", cwd=self.root)
        assert not child.calls

    def test_public_signatures_are_inspectable_without_loading_optional_dependencies(self) -> None:
        script = """import importlib, inspect, sys
names = {
    'archive_changelog': ('group_by_minor', 'plan_archives'),
    'common_measurement': ('validate_run_policy',),
    'complete_runs': ('validate_run_evidence',),
    'coverage': ('coverage_entries', 'filter_entries'),
    'measurement': ('load_measurement', 'measure_pair'),
    'notebooks': ('Notebook', 'generated_state', 'clear_node', 'serialize'),
    'release_metadata': ('main',),
    'release_publishing': ('check_metadata', 'check_reviewed_release', 'publish_reviewed_release', 'verify_publication'),
}
count = 0
for name, functions in names.items():
    module = importlib.import_module('research_repo_tools.' + name)
    for name in functions:
        signature = inspect.signature(getattr(module, name))
        assert signature.parameters, name
        count += 1
assert 'nbformat' not in sys.modules and 'pypdf' not in sys.modules
print(count)
"""
        result = run_command(sys.executable, ["-I", "-c", script], cwd=self.root)
        assert result.stdout.strip() == "17"

    def test_live_results_have_no_captured_streams(self, subtests) -> None:
        for markers in ((), (b"marker",)):
            with subtests.test(markers=markers):
                result = run_command_live(sys.executable, ["-I", "-c", "print('marker')"], stdout_markers=markers)
                assert_type(result, subprocess.CompletedProcess[None])
                assert_type(result.stdout, None)
                assert_type(result.stderr, None)
                assert result.stdout is None
                assert result.stderr is None
                assert result.returncode == 0

    def test_selected_files_and_child_share_the_replacement_environment(self, git_mutations_allowed) -> None:
        # Select tracked files from a separate index. Ambient selection would
        # miss the ignored input retained only in that caller-selected index.
        git_env = git_environment()
        fixture_git(self.root, "init", "--template=", env=git_env)
        (self.root / ".gitignore").write_bytes(b"*.txt\n")
        (self.root / "ambient.txt").write_bytes(b"ambient")
        (self.root / "selected.txt").write_bytes(b"selected")
        fixture_git(self.root, "add", "-f", "ambient.txt", env=git_env)
        alternate = {**git_env, "GIT_INDEX_FILE": str(self.root / ".git" / "selected-index"), "API_SELECTION": "replacement"}
        fixture_git(self.root, "add", "-f", "selected.txt", env=alternate)
        original = dict(alternate)
        script = "import os,sys; assert os.environ['API_SELECTION']=='replacement'; assert sys.argv[1:]==['./selected.txt']"
        assert run_selected(self.root, [sys.executable, "-I", "-c", script], include=("*.txt",), env=MappingProxyType(alternate)) == 1
        assert alternate == original

    def test_selected_file_commands_reject_scalar_strings_before_resolution(self, subtests) -> None:
        for files in ((), ("input.txt",)):
            for command in ("echo", b"echo"):
                with (
                    subtests.test(files=files, command=command),
                    substitute("research_repo_tools.selection.select_files", returns(files)),
                    substitute("research_repo_tools.selection.resolve_executable", raises(AssertionError("must not resolve malformed command"))),
                    pytest.raises(ValueError, match="argument vector"),
                ):
                    run_selected(self.root, command)  # ty: ignore[invalid-argument-type] -- malformed public boundary input

    def test_resolution_and_literal_arguments(self) -> None:
        python = resolve_executable(sys.executable)
        assert python.is_absolute()
        assert resolve_executable(python.name, env={"PATH": str(python.parent)}) == python
        # The interpreter and temporary consumer can be on different Windows
        # drives. Test a relative executable from its own directory instead.
        relative = Path("..") / python.parent.name / python.name
        assert resolve_executable(relative, cwd=python.parent).resolve() == python.resolve()
        with pytest.raises(ExecutableNotFoundError):
            resolve_executable("absent-public-api-command", env={"PATH": str(self.root)})
        with pytest.raises(ExecutableNotFoundError):
            run_command("absent-public-api-command")
        probe = "import os,sys; print(os.getcwd()); print(sys.argv[1]); print(os.environ['API_MARKER'])"
        result = run_command(python, ["-c", probe, "a b; $(literal)"], cwd=self.root, env={**os.environ, "API_MARKER": "é", "PYTHONIOENCODING": "utf-8"})
        assert result.returncode == 0
        assert result.stdout.splitlines() == [str(self.root), "a b; $(literal)", "é"]
        assert result.stderr == ""

    @pytest.mark.skipif(not (sys.platform == "win32"), reason="native Windows environment and filesystem rules")
    def test_windows_replacement_environment_controls_path_and_extension_order(self, subtests) -> None:
        tools = self.root / "tools"
        tools.mkdir()
        first, second = tools / "probe.RRTFIRST", tools / "probe.RRTSECOND"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        fallback = tools / "probe.RRTFIRST.RRTSECOND"
        fallback.write_bytes(b"fallback")
        for path_key, extension_key in (("PATH", "PATHEXT"), ("Path", "PathExt"), ("path", "pathext")):
            with subtests.test(path_key=path_key, extension_key=extension_key):
                supplied = {path_key: "tools", extension_key: ".RRTSECOND;.RRTFIRST"}
                assert resolve_executable("probe", cwd=self.root, env=supplied) == second
                assert resolve_executable("tools/probe", cwd=self.root, env=supplied) == second
                assert resolve_executable(Path("tools/probe"), cwd=self.root, env=supplied) == second
                # A recognized extension wins before appended fallback suffixes,
                # even when it appears later in PATHEXT or differs in case.
                assert resolve_executable("probe.rrtfirst", cwd=self.root, env=supplied) == first
                assert supplied == {path_key: "tools", extension_key: ".RRTSECOND;.RRTFIRST"}
                with pytest.raises(ExecutableNotFoundError):
                    resolve_executable(Path("probe"), cwd=self.root, env=supplied)
                with pytest.raises(ExecutableNotFoundError):
                    resolve_executable("probe", cwd=self.root, env={path_key: "tools", extension_key: ".UNAVAILABLE"})
        first.unlink()
        supplied = {"Path": "tools", "PathExt": ".RRTSECOND;.RRTFIRST"}
        assert resolve_executable(first.name, cwd=self.root, env=supplied) == fallback

    @pytest.mark.skipif(not (sys.platform == "win32"), reason="native Windows PATHEXT defaults")
    def test_windows_missing_or_empty_pathext_uses_default_without_ambient_fallback(self, subtests) -> None:
        executable = self.root / "probe.EXE"
        executable.write_bytes(b"discovery fixture")
        for supplied in ({}, {"pathext": ""}):
            with subtests.test(env=supplied):
                assert resolve_executable(Path("probe"), cwd=self.root, env=supplied) == executable
                assert resolve_executable(executable, env=supplied) == executable
        for extension in (".CUSTOM", ";"):
            with subtests.test(pathext=extension), pytest.raises(ExecutableNotFoundError):
                resolve_executable(executable, env={"pathext": extension})

    def test_bytes_and_explicit_text_encoding(self, subtests) -> None:
        echo = ["-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]
        for payload in (b"line\n", b"line\r\n", b"mixed\r\n\x00\xff"):
            with subtests.test(payload=payload):
                assert run_command_bytes(sys.executable, echo, input=payload).stdout == payload
        assert run_command(sys.executable, echo, input="café\r\n", encoding="latin-1").stdout == "café\r\n"
        bad = ["-c", "import sys; sys.stdout.buffer.write(b'\\xff')"]
        with pytest.raises(UnicodeDecodeError):
            run_command(sys.executable, bad)
        assert run_command(sys.executable, bad, errors="replace").stdout == "�"
        assert run_command(sys.executable, ["-c", "print('ok')"], timeout=None).stdout.strip() == "ok"

    def test_command_failures_preserve_raw_diagnostics(self) -> None:
        fail = ["-c", "import sys; sys.stdout.buffer.write(b'partial\\xff'); sys.stderr.buffer.write(b'failed\\xff'); sys.exit(17)"]
        with pytest.raises(subprocess.CalledProcessError) as raised:
            run_command(sys.executable, fail)
        error = raised.value
        assert error.returncode == 17
        assert error.stdout == b"partial\xff"
        assert error.stderr == b"failed\xff"
        assert str(resolve_executable(sys.executable)) in error.cmd
        assert "failed�" in format_exception_diagnostics(error)
        assert run_command_bytes(sys.executable, fail, check=False).returncode == 17
        assert run_command(sys.executable, fail, check=False, errors="replace").returncode == 17

    def test_timeout_retains_partial_output(self) -> None:
        args = ["-c", "import sys,time; print('started', flush=True); print('waiting', file=sys.stderr, flush=True); time.sleep(30)"]
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            run_command(sys.executable, args, timeout=2)
        assert b"started" in (raised.value.stdout or b"")
        assert b"waiting" in (raised.value.stderr or b"")
        assert "timed out" in format_exception_diagnostics(raised.value)

    def test_nested_diagnostics_preserve_recovery_notes(self) -> None:
        command = subprocess.CalledProcessError(3, ["native", "measure"], stderr=b"partial\xff")
        command.add_note("native output retained")
        cleanup = OSError("lock removal failed")
        cleanup.add_note("inspect retained checkpoint before resuming")
        failure = ExceptionGroup("acquisition and cleanup failed", [command, cleanup])
        failure.add_note("owner must verify exclusive access\n\x1b[31mrecovery required\x1b[0m")
        rendered = format_exception_diagnostics(failure)
        for expected in ("partial�", "native output retained", "inspect retained checkpoint before resuming", "owner must verify exclusive access"):
            assert expected in rendered
        single_line = format_exception_diagnostics(failure, single_line=True)
        assert "recovery required" in single_line
        assert "\n" not in single_line
        assert "\x1b" not in single_line

    def test_invalid_options_do_not_launch(self, subtests) -> None:
        marker = self.root / "launched"
        args = ["-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()", str(marker)]
        for timeout in (True, 0, -1, 10**400, float("inf"), float("nan")):
            for runner in (run_command_bytes, run_command_live):
                with subtests.test(timeout=timeout, runner=runner.__name__), pytest.raises(ValueError):
                    runner(sys.executable, args, timeout=timeout)
        with pytest.raises(LookupError):
            run_command(sys.executable, args, encoding="missing-codec")
        with pytest.raises(LookupError):
            run_command(sys.executable, args, errors="missing-error-handler")
        with pytest.raises(LookupError):
            run_command(sys.executable, args, encoding="hex")
        with pytest.raises(TypeError):
            run_command_bytes(sys.executable, "--version")
        assert not marker.exists()

    def test_git_bytes_and_clean_filters(self, isolated_git_environment) -> None:
        # hash-object without -w can apply configured filters outside a Git
        # repository: no index, ref, config, or object-store mutations are needed.
        source = self.root / "données.txt"
        filter_script = self.root / "filter.py"
        filter_script.write_text(
            "import pathlib,sys\npayload = sys.stdin.buffer.read()\npathlib.Path('filter-input').write_bytes(payload)\nsys.stdout.buffer.write(b'clean:' + payload)\n",
            encoding="utf-8",
            newline="\n",
        )
        attributes = self.root / "attributes"
        attributes.write_bytes(b"*.txt filter=fixture -text\n")
        clean = f"{shlex.quote(Path(sys.executable).as_posix())} {shlex.quote(filter_script.as_posix())}"
        for payload in (b"line\n", b"line\r\n", b"caf\xc3\xa9\r\n\xff"):
            source.write_bytes(payload)
            raw = run_git_bytes(["--no-pager", "hash-object", "--no-filters", "--stdin"], cwd=self.root, input=payload).stdout.strip()
            expected = hashlib.sha1(f"blob {len(payload)}\0".encode() + payload).hexdigest().encode()
            assert raw == expected
            args = [
                "--no-pager",
                "-c",
                f"core.attributesfile={attributes}",
                "-c",
                f"filter.fixture.clean={clean}",
                "-c",
                "filter.fixture.required=true",
                "hash-object",
            ]
            stdin = run_git_bytes([*args, f"--path={source.name}", "--stdin"], cwd=self.root, input=payload).stdout
            assert (self.root / "filter-input").read_bytes() == payload
            disk = run_git_bytes([*args, source.name], cwd=self.root).stdout
            assert stdin == disk
            assert stdin.strip() != raw
        assert run_git_bytes(["--no-pager", "invalid-public-api-command"], cwd=self.root, check=False).returncode != 0


class TestPublication(ConsumerCase):
    def test_existing_long_file_and_directory_names_leave_room_for_staging(self) -> None:
        target = self.root / ("x" * 250)
        target.write_bytes(b"old")
        replace_many({target: b"replacement"})
        assert target.read_bytes() == b"replacement"
        directory = self.root / ("y" * 250)
        directory.mkdir()
        with publish_directory(directory) as staging:
            (staging / "report").write_bytes(b"result")
        assert (directory / "report").read_bytes() == b"result"
        assert set(self.root.iterdir()) == {target, directory}

    def test_unavailable_filesystem_root_fails_before_staging(self) -> None:
        target = self.root / "missing" / "report"
        visited_anchor = False

        def unavailable(path: Path) -> None:
            """Model an unavailable drive and bound the regression if the walk repeats."""
            nonlocal visited_anchor
            if path == path.parent:
                assert not visited_anchor, "filesystem root was visited twice"
                visited_anchor = True

        with substitute("research_repo_tools.files._entry_stat", unavailable), pytest.raises(FileNotFoundError):
            replace_many({target: b"report"})
        assert visited_anchor
        assert list(self.root.iterdir()) == []

    def test_concurrently_created_parent_is_usable_and_preserved_on_failure(self) -> None:
        parent = self.root / "new"
        target = parent / "report"
        mkdir = Path.mkdir

        def competing_mkdir(path: Path) -> None:
            """Let a competing writer create the parent immediately before this one."""
            assert path == parent
            mkdir(path)
            mkdir(path)

        with (
            attribute(Path, "mkdir", competing_mkdir),
            substitute("os.fsync", raises(OSError("cannot sync"))),
            pytest.raises(OSError, match="cannot sync"),
        ):
            replace_many({target: b"report"})
        assert parent.is_dir()
        assert list(parent.iterdir()) == []

    def test_expected_snapshots_guard_replacements_and_unchanged_inputs(self) -> None:
        first, context = self.root / "first", self.root / "context"
        first.write_bytes(b"original\r\n")
        context.write_bytes(b"context\x00\xff")
        snapshots = {first: first.read_bytes(), context: context.read_bytes()}
        context.write_bytes(b"editor save\r\n")
        with pytest.raises(ValueError, match="file changed before publication"):
            replace_many({first: b"candidate"}, expected=snapshots)
        assert first.read_bytes() == snapshots[first]
        assert context.read_bytes() == b"editor save\r\n"
        assert set(self.root.iterdir()) == {first, context}
        with pytest.raises(ValueError, match="cover every replacement"):
            replace_many({first: b"candidate"}, expected={context: context.read_bytes()})
        replace_many({first: b"candidate\r\n"}, expected={first: first.read_bytes(), context: context.read_bytes()})
        assert first.read_bytes() == b"candidate\r\n"
        assert context.read_bytes() == b"editor save\r\n"

    def test_publication_preserves_bytes_and_permissions(self) -> None:
        first, second = self.root / "existing", self.root / "nested/données.bin"
        first.write_bytes(b"original")
        first.chmod(0o640)
        mode = stat.S_IMODE(first.stat().st_mode)
        replace_many({first: b"new\r\n\xff", second: b"new\x00\n"})
        assert first.read_bytes() == b"new\r\n\xff"
        assert second.read_bytes() == b"new\x00\n"
        assert stat.S_IMODE(first.stat().st_mode) == mode
        if os.name != "nt":
            assert stat.S_IMODE(second.stat().st_mode) == 0o600
        assert set(self.root.rglob("*")) == {first, second, second.parent}
        replace_many({})

    def test_invalid_targets_leave_no_directories(self) -> None:
        target = self.root / "new/file"
        with pytest.raises(ValueError, match="duplicate target"):
            replace_many({target: b"a", target.parent / "../new/file": b"b"})
        with pytest.raises(ValueError, match="overlapping"):
            replace_many({target.parent: b"a", target: b"b"})
        with pytest.raises(IsADirectoryError):
            replace_many({self.root: b"a"})
        with pytest.raises(TypeError, match="payloads must be bytes"):
            replace_many({target: "text"})  # ty: ignore[invalid-argument-type]
        assert list(self.root.iterdir()) == []

    def test_portable_aliases_are_rejected_before_creating_targets(self, subtests) -> None:
        # Keep different Path keys even on Windows, where a dict collapses
        # simple case-only duplicates before replace_many can inspect them.
        for first, second in (("new/file", "NEW/../NEW/FILE"), ("café/data", "cafe\u0301/data")):
            with subtests.test(first=first, second=second), pytest.raises(ValueError, match="duplicate"):
                replace_many({self.root / first: b"payload", self.root / second: b"manifest"})
            assert list(self.root.iterdir()) == []
        for first, second in (("NEW", "new/file"), ("café/data", "cafe\u0301")):
            with subtests.test(first=first, second=second), pytest.raises(ValueError, match="overlapping"):
                replace_many({self.root / first: b"payload", self.root / second: b"manifest"})
            assert list(self.root.iterdir()) == []

    def test_distinct_hard_links_remain_separate_publication_targets(self) -> None:
        first, second = self.root / "first", self.root / "second"
        first.write_bytes(b"original")
        second.hardlink_to(first)
        assert first.samefile(second)
        replace_many({first: b"one", second: b"two"})
        assert first.read_bytes() == b"one"
        assert second.read_bytes() == b"two"

    @pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
    def test_symlinks_and_resolved_parent_aliases(self, relative: bool) -> None:
        target, link = self.root / "original", self.root / "link"
        target.write_bytes(b"original")
        try:
            link.symlink_to(target.name if relative else target)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                pytest.skip(f"native symlink privilege unavailable: {error}")
            raise
        original_link = os.readlink(link)
        assert link.samefile(target)
        with pytest.raises(ValueError, match="symlink"):
            replace_many({link: b"candidate"})
        assert link.is_symlink()
        assert os.readlink(link) == original_link
        assert link.samefile(target)
        assert target.read_bytes() == b"original"
        link.unlink()
        link.symlink_to("absent" if relative else self.root / "absent")
        dangling_link = os.readlink(link)
        with pytest.raises(ValueError, match="symlink"):
            replace_many({link: b"candidate"})
        assert link.is_symlink()
        assert os.readlink(link) == dangling_link
        assert not (self.root / "absent").exists()
        parent_link = self.root / "directory-link"
        parent_link.symlink_to("." if relative else self.root, target_is_directory=True)
        original_parent = os.readlink(parent_link)
        assert parent_link.samefile(self.root)
        with pytest.raises(ValueError, match="duplicate"):
            replace_many({target: b"one", parent_link / target.name: b"two"})
        assert parent_link.is_symlink()
        assert os.readlink(parent_link) == original_parent
        assert parent_link.samefile(self.root)
        assert target.read_bytes() == b"original"
        replace_many({parent_link / target.name: b"changed"})
        assert target.read_bytes() == b"changed"
        assert parent_link.is_symlink()
        assert os.readlink(parent_link) == original_parent
        assert parent_link.samefile(self.root)

    def test_staging_failure_keeps_original_and_cleans_up(self) -> None:
        target = self.root / "existing"
        target.write_bytes(b"original")
        failure = OSError("sync failed")
        with substitute("os.fsync", raises(failure)), pytest.raises(OSError) as raised:
            replace_many({target: b"candidate", self.root / "nested/new": b"new"})
        assert raised.value is failure
        assert target.read_bytes() == b"original"
        assert list(self.root.iterdir()) == [target]

    def test_cleanup_failure_does_not_mask_staging_error(self, caplog) -> None:
        target = self.root / "existing"
        target.write_bytes(b"original")
        failure = OSError("sync failed")
        with (
            substitute("os.fsync", raises(failure)),
            attribute(Path, "unlink", raises(PermissionError("cleanup denied"))),
            caplog.at_level("WARNING"),
            pytest.raises(OSError) as raised,
        ):
            replace_many({target: b"candidate"})
        assert raised.value is failure
        assert target.read_bytes() == b"original"
        assert any("cleanup denied" in message for message in caplog.messages)

    def test_partial_parent_creation_is_cleaned_up(self) -> None:
        target = self.root / "new/blocked/file"
        original = Path.mkdir
        failure = PermissionError("parent creation denied")

        def mkdir(path: Path, *args, **kwargs) -> None:
            if path == target.parent:
                raise failure
            original(path, *args, **kwargs)

        with attribute(Path, "mkdir", mkdir), pytest.raises(PermissionError) as raised:
            replace_many({target: b"candidate"})
        assert raised.value is failure
        assert list(self.root.iterdir()) == []

    def test_failed_replacement_rolls_back_in_reverse(self) -> None:
        first, new, last = self.root / "first", self.root / "nested/new", self.root / "last"
        first.write_bytes(b"original\r\n\xff")
        original = Path.replace
        failure = PermissionError("replacement denied")

        def replace(source: Path, target: Path) -> Path:
            if target == first and source.suffix == ".tmp":
                assert list(new.parent.glob("*.tmp"))
                assert next(self.root.glob("*.bak")).read_bytes() == b"original\r\n\xff"
            if target == last:
                raise failure
            return original(source, target)

        with attribute(Path, "replace", replace), pytest.raises(PermissionError) as raised:
            replace_many({first: b"candidate", new: b"new", last: b"last"})
        assert raised.value is failure
        assert first.read_bytes() == b"original\r\n\xff"
        assert list(self.root.iterdir()) == [first]

    def test_interrupt_after_replacement_restores_original_files(self, subtests) -> None:
        for existing in (False, True):
            for interrupted_target in ("first", "second"):
                with subtests.test(existing=existing, interrupted_target=interrupted_target), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory).resolve()
                    first, second = root / "first", root / "second"
                    first.write_bytes(b"original first\r\n\xff")
                    if existing:
                        second.write_bytes(b"original second\x00")
                    expected = {path.name: path.read_bytes() for path in root.iterdir()}
                    original = Path.replace
                    failure = KeyboardInterrupt("interrupted after replacement")

                    def replace(source: Path, target: Path) -> Path:
                        result = original(source, target)
                        if source.suffix == ".tmp" and target.name == interrupted_target:
                            raise failure
                        return result

                    with attribute(Path, "replace", replace), pytest.raises(KeyboardInterrupt) as raised:
                        replace_many({first: b"new first", second: b"new second"})
                    assert raised.value is failure
                    assert {path.name: path.read_bytes() for path in root.iterdir()} == expected

    def test_interrupted_file_recovery_restores_other_targets_and_retains_backups(self, subtests) -> None:
        for completed in (False, True):
            with subtests.test(completed=completed), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                first, second = root / "first", root / "second"
                first.write_bytes(b"original first")
                second.write_bytes(b"original second\r\n\xff")
                original = Path.replace
                failure = OSError("publication failed after replacement")
                interruption = KeyboardInterrupt("recovery interrupted")

                def replace(source: Path, target: Path) -> Path:
                    if target == second and source.suffix == ".bak":
                        if completed:
                            original(source, target)
                        raise interruption
                    result = original(source, target)
                    if target == second and source.suffix == ".tmp":
                        raise failure
                    return result

                # Capture interrupts too, then assert the exact error and state
                # so a regression fails the test instead of stopping the suite.
                with attribute(Path, "replace", replace), pytest.raises(BaseException) as raised:
                    replace_many({first: b"new first", second: b"new second"})
                assert first.read_bytes() == b"original first"
                if completed:
                    assert raised.value is failure
                    assert second.read_bytes() == b"original second\r\n\xff"
                    assert set(root.iterdir()) == {first, second}
                else:
                    assert isinstance(raised.value, BaseExceptionGroup)
                    assert raised.value.exceptions[0] is failure
                    detail = raised.value.exceptions[1]
                    assert isinstance(detail, RecoveryError)
                    assert isinstance(detail, RecoveryError) and detail.backup is not None
                    assert detail.target == second
                    assert detail.__cause__ is interruption
                    assert detail.backup.read_bytes() == b"original second\r\n\xff"
                    assert second.read_bytes() == b"new second"
                    assert set(root.iterdir()) == {first, second, detail.backup}

    def test_incomplete_rollback_has_structured_recovery(self) -> None:
        first, last = self.root / "first", self.root / "last"
        first.write_bytes(b"original\xff")
        original = Path.replace
        failure, recovery = OSError("publish failed"), PermissionError("restore failed")

        def replace(source: Path, target: Path) -> Path:
            if target == last:
                raise failure
            if source.suffix == ".bak":
                raise recovery
            return original(source, target)

        with attribute(Path, "replace", replace), pytest.raises(ExceptionGroup, match="rollback was incomplete") as raised:
            replace_many({first: b"candidate", last: b"candidate"})
        assert raised.value.exceptions[0] is failure
        detail = raised.value.exceptions[1]
        assert isinstance(detail, RecoveryError)
        assert isinstance(detail, RecoveryError) and detail.backup is not None
        assert detail.target == first
        assert detail.backup.read_bytes() == b"original\xff"
        assert detail.__cause__ is recovery
        assert first.read_bytes() == b"candidate"
        diagnostic = format_exception_diagnostics(raised.value)
        assert str(detail.backup) in diagnostic
        assert "publish failed" in diagnostic
        assert "restore failed" in diagnostic
        assert set(self.root.iterdir()) == {first, detail.backup}

    def test_new_file_recovery_failure_reports_target_without_backup(self) -> None:
        first, last = self.root / "first", self.root / "last"
        original_replace, original_unlink = Path.replace, Path.unlink
        failure = OSError("publish failed")

        def replace(source: Path, target: Path) -> Path:
            if target == last:
                raise failure
            return original_replace(source, target)

        def unlink(path: Path, *args, **kwargs) -> None:
            if path == first:
                raise PermissionError("removal denied")
            original_unlink(path, *args, **kwargs)

        with attribute(Path, "replace", replace), attribute(Path, "unlink", unlink), pytest.raises(ExceptionGroup) as raised:
            replace_many({first: b"new", last: b"new"})
        assert raised.value.exceptions[0] is failure
        detail = raised.value.exceptions[1]
        assert isinstance(detail, RecoveryError)
        assert detail.target == first
        assert detail.backup is None
        assert first.read_bytes() == b"new"
        assert list(self.root.iterdir()) == [first]


class TestDirectoryPublication:
    def test_inaccessible_backup_survives_failed_verification(self, tmp_path, monkeypatch):
        target = tmp_path.resolve() / "out"
        target.mkdir()
        (target / "original").write_bytes(b"old")
        failure = ValueError("verification failed")

        def verify(folder):
            if folder != target:
                assert (folder / "original").read_bytes() == b"old"
                deny_stat_once(monkeypatch, folder)
                raise failure

        def publish():
            with publish_directory(target, verify_existing=verify) as candidate:
                (candidate / "result").write_bytes(b"new")

        with pytest.raises(ExceptionGroup) as caught:
            publish()
        primary, recovery = caught.value.exceptions
        assert primary is failure
        assert isinstance(recovery, RecoveryError) and isinstance(recovery.__cause__, PermissionError)
        assert recovery.target == target and recovery.backup is not None
        assert (recovery.backup / "original").read_bytes() == b"old"
        assert str(recovery.backup) in str(caught.value)

    def test_existing_content_guard_preserves_a_file_created_during_generation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            output = root / "approved"
            output.mkdir()

            def require_empty(path: Path) -> None:
                if any(path.iterdir()):
                    raise ValueError("output contains existing work")

            with pytest.raises(ValueError, match="output contains existing work"), publish_directory(output, verify_existing=require_empty) as stage:
                (stage / "package.whl").write_bytes(b"verified")
                (output / "keep.txt").write_bytes(b"concurrent local work")
            assert [p.name for p in output.iterdir()] == ["keep.txt"]
            assert (output / "keep.txt").read_bytes() == b"concurrent local work"
            assert list(root.iterdir()) == [output]

    def test_read_only_generated_files_preserve_bytes_and_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory).resolve() / "reports"
            try:
                with publish_directory(output) as stage:
                    generated = stage / "read-only.bin"
                    generated.write_bytes(b"readonly\r\n\xff")
                    generated.chmod(0o444)
                    expected_mode = stat.S_IMODE(generated.stat().st_mode)
                assert (output / "read-only.bin").read_bytes() == b"readonly\r\n\xff"
                assert stat.S_IMODE((output / "read-only.bin").stat().st_mode) == expected_mode
            finally:
                # Windows cleanup needs write access even after the assertion.
                if (output / "read-only.bin").exists():
                    (output / "read-only.bin").chmod(0o600)

    def test_complete_generation_removes_stale_members_and_empty_generations_are_supported(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory).resolve() / "figures"
            with publish_directory(output) as stage:
                (stage / "old.png").write_bytes(b"old\r\n\xff")
                (stage / "nested").mkdir()
                (stage / "nested/old.png").write_bytes(b"old")
            with publish_directory(output) as stage:
                assert (output / "old.png").read_bytes() == b"old\r\n\xff"
                (stage / "new.png").write_bytes(b"new\r\n\xff")
            assert [path.name for path in output.iterdir()] == ["new.png"]
            assert (output / "new.png").read_bytes() == b"new\r\n\xff"
            with publish_directory(output):
                pass
            assert list(output.iterdir()) == []
            assert list(output.parent.iterdir()) == [output]

    def test_generation_and_commit_failures_restore_the_original_directory(self, subtests):
        from research_repo_tools import files

        for phase in ("generation", "commit", "move-original"):
            with subtests.test(phase=phase), tempfile.TemporaryDirectory() as directory:
                output = Path(directory).resolve() / "reports"
                output.mkdir()
                (output / "old").write_bytes(b"original\r\n")
                native = files._replace_path

                def replace(source, destination):
                    if phase == "commit" and source.name == "candidate" or phase == "move-original" and source == output:
                        raise OSError("injected publication failure")
                    native(source, destination)

                with attribute(files, "_replace_path", replace), pytest.raises(OSError, match="injected"):
                    with publish_directory(output) as stage:
                        (stage / "new").write_bytes(b"candidate")
                        if phase == "generation":
                            raise OSError("injected generation failure")
                assert (output / "old").read_bytes() == b"original\r\n"
                assert list(output.parent.iterdir()) == [output]

    def test_incomplete_rollback_retains_the_original_tree_and_recovery_location(self):
        from research_repo_tools import files

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory).resolve() / "reports"
            output.mkdir()
            (output / "old").write_bytes(b"recovery\xff")
            native = files._replace_path

            def replace(source, destination):
                if source.name in {"candidate", "previous"}:
                    raise OSError("injected filesystem failure")
                native(source, destination)

            with attribute(files, "_replace_path", replace), pytest.raises(ExceptionGroup) as caught:
                with publish_directory(output) as stage:
                    (stage / "new").write_bytes(b"candidate")
            primary, recovery = caught.value.exceptions
            assert isinstance(primary, OSError)
            assert isinstance(recovery, RecoveryError)
            assert recovery.backup is not None
            assert recovery.target == output
            assert (recovery.backup / "old").read_bytes() == b"recovery\xff"
            assert not (recovery.backup.parent / "candidate").exists()
            assert str(recovery.backup) in str(caught.value)

    def test_interruption_after_each_completed_rename_restores_original_state(self, subtests):
        from research_repo_tools import files

        for existing, phase in ((True, "move-original"), (True, "commit"), (False, "commit")):
            with subtests.test(existing=existing, phase=phase), tempfile.TemporaryDirectory() as directory:
                output = Path(directory).resolve() / "reports"
                if existing:
                    output.mkdir()
                    (output / "original").write_bytes(b"original\r\n\xff")
                native = files._replace_path
                interrupted = False

                def replace(source, destination):
                    nonlocal interrupted
                    native(source, destination)
                    if not interrupted and (phase == "move-original" and source == output or phase == "commit" and source.name == "candidate"):
                        interrupted = True
                        raise KeyboardInterrupt("injected after rename")

                with attribute(files, "_replace_path", replace), pytest.raises(KeyboardInterrupt):
                    with publish_directory(output) as stage:
                        (stage / "candidate").write_bytes(b"candidate")
                if existing:
                    assert (output / "original").read_bytes() == b"original\r\n\xff"
                    assert list(output.parent.iterdir()) == [output]
                else:
                    assert list(output.parent.iterdir()) == []

    def test_interruption_during_recovery_preserves_original_state_or_backup(self, subtests):
        from research_repo_tools import files

        for existing, phase in ((True, "move-candidate"), (True, "restore-original"), (False, "move-candidate")):
            with subtests.test(existing=existing, phase=phase), tempfile.TemporaryDirectory() as directory:
                output = Path(directory).resolve() / "reports"
                if existing:
                    output.mkdir()
                    (output / "original").write_bytes(b"original\r\n\xff")
                native = files._replace_path
                primary = KeyboardInterrupt("commit interrupted after rename")
                secondary = KeyboardInterrupt("recovery interrupted after rename")

                def replace(source, destination):
                    native(source, destination)
                    if source.name == "candidate" and destination == output:
                        raise primary
                    if phase == "move-candidate" and destination.name == "candidate" or phase == "restore-original" and source.name == "previous":
                        raise secondary

                retained = existing and phase == "move-candidate"
                with (
                    attribute(files, "_replace_path", replace),
                    pytest.raises(BaseExceptionGroup if retained else KeyboardInterrupt) as caught,
                ):
                    with publish_directory(output) as stage:
                        (stage / "new").write_bytes(b"candidate")
                if retained:
                    assert isinstance(caught.value, BaseExceptionGroup)
                    error, recovery = caught.value.exceptions
                    assert error is primary
                    assert isinstance(recovery, RecoveryError)
                    assert recovery.backup is not None
                    assert recovery.__cause__ is secondary
                    assert recovery.target == output
                    assert (recovery.backup / "original").read_bytes() == b"original\r\n\xff"
                    assert not (recovery.backup.parent / "candidate").exists()
                    assert not output.exists()
                else:
                    assert caught.value is primary
                    if existing:
                        assert (output / "original").read_bytes() == b"original\r\n\xff"
                        assert list(output.iterdir()) == [output / "original"]
                        assert list(output.parent.iterdir()) == [output]
                    else:
                        assert list(output.parent.iterdir()) == []

    def test_absent_destination_failure_removes_transaction_parents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with pytest.raises(RuntimeError, match="generation"):
                with publish_directory(root / "new/nested/reports"):
                    raise RuntimeError("generation failure")
            assert list(root.iterdir()) == []

    def test_generated_junction_is_rejected_before_traversal_or_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory).resolve() / "figures"
            output.mkdir()
            (output / "original").write_bytes(b"original")
            junction = None
            native_iterdir = Path.iterdir

            def iterdir(path):
                assert path != junction, "generated junction was traversed"
                return native_iterdir(path)

            # Keep the focused Windows model active through public context exit.
            # Path.iterdir is limited to generation traversal, not rmtree cleanup.
            with (
                attribute(Path, "is_junction", lambda path: path == junction),
                attribute(Path, "iterdir", iterdir),
                pytest.raises(ValueError, match="link or special entry"),
            ):
                with publish_directory(output) as stage:
                    junction = stage / "junction"
                    junction.mkdir()
            assert (output / "original").read_bytes() == b"original"
            assert list(output.parent.iterdir()) == [output]
