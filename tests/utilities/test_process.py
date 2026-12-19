"""Shared subprocess utils behavior and regression cases."""

import io
import math
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, assert_type

import pytest

from research_repo_tools import process as subprocess_utils
from research_repo_tools.process import (
    DEFAULT_COMMAND_TIMEOUT_SECONDS,
    ExecutableNotFoundError,
    cpu_description,
    format_exception_diagnostics,
    get_safe_executable,
    resolve_executable,
    run_cargo_command,
    run_git_command,
    run_git_command_with_input,
    run_safe_command,
)
from tests.doubles import Recorder, attribute, expected_call, returns, substitute
from tests.fixture_environment import git_environment


@pytest.mark.parametrize("elapsed", [1.0, 11.0])
def test_live_deadline_includes_the_final_marker_chunk(monkeypatch, elapsed):
    """An otherwise successful search must finish before the original deadline."""
    now = 0.0
    open_spool = subprocess_utils.open_spool

    @contextmanager
    def delayed_read(path):
        with open_spool(path) as reader:

            def read(size):
                nonlocal now
                data = reader.read(size)
                now = elapsed
                return data

            yield SimpleNamespace(read=read)

    monkeypatch.setattr(subprocess_utils, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(subprocess_utils, "open_spool", delayed_read)
    arguments = (sys.executable, ["-I", "-c", "print('marker')"])
    if elapsed > 10:
        with pytest.raises(subprocess.TimeoutExpired) as caught:
            subprocess_utils.run_command_live(*arguments, timeout=10, stdout_markers=(b"marker",))
        assert caught.value.timeout == 10
    else:
        assert subprocess_utils.run_command_live(*arguments, timeout=10, stdout_markers=(b"marker",)).returncode == 0


@pytest.fixture(autouse=True)
def invocation_directory(tmp_path, monkeypatch):
    """Keep generic subprocess tests independent of Git and the checkout."""
    monkeypatch.chdir(tmp_path)
    for name in tuple(os.environ):
        if name.upper().startswith("GIT_"):
            monkeypatch.delenv(name)
    for name, value in git_environment().items():
        if name.startswith("GIT_"):
            monkeypatch.setenv(name, value)


class TestGetSafeExecutable:
    @pytest.mark.parametrize("command", ["echo", "git", "ls"])
    def test_finds_existing_executables(self, command) -> None:
        """Test that it finds common executables."""
        if sys.platform.startswith("win") and command in {"ls", "echo"}:
            pytest.skip(f"{command} may not be an external executable on Windows")
        result = get_safe_executable(command)
        assert isinstance(result, str)
        assert len(result) > 0
        assert Path(result).name.startswith(command)
        assert Path(result).is_absolute()

    def test_raises_on_nonexistent_executable(self) -> None:
        command = "definitely-nonexistent-command-xyz"
        with pytest.raises(ExecutableNotFoundError) as caught:
            get_safe_executable(command)
        assert isinstance(caught.value, Exception)
        assert str(caught.value) == f"Required executable '{command}' not found in PATH or at the explicit path"

    def test_returns_full_executable_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        selected = str(tmp_path / "bin" / "git")
        monkeypatch.setattr(subprocess_utils.shutil, "which", lambda _command: selected)
        monkeypatch.setattr(subprocess_utils, "_find_windows_executable", lambda _command, _pathext: selected)
        assert get_safe_executable("git") == selected

    def test_raises_when_executable_is_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(subprocess_utils.shutil, "which", lambda _command: None)
        monkeypatch.setattr(subprocess_utils, "_find_windows_executable", lambda _command, _pathext: None)
        with pytest.raises(ExecutableNotFoundError, match="Required executable 'git' not found in PATH"):
            get_safe_executable("git")


class TestExecutableEnvironment:
    @pytest.mark.parametrize("path_key,extension_key", [("PATH", "PATHEXT"), ("Path", "PathExt"), ("path", "pathext")])
    def test_windows_mapping_names_are_case_insensitive(self, path_key, extension_key):
        supplied = {path_key: "selected-tools", extension_key: ".SECOND;.FIRST"}
        assert subprocess_utils._windows_environment(supplied) == {"PATH": "selected-tools", "PATHEXT": ".SECOND;.FIRST"}
        assert supplied == {path_key: "selected-tools", extension_key: ".SECOND;.FIRST"}

    @pytest.mark.parametrize(
        "command,pathext,expected",
        [
            ("tool", ".CMD;.EXE", ("tool.CMD", "tool.EXE")),
            ("tool.eXe", ".CMD;.EXE", ("tool.eXe", "tool.eXe.CMD", "tool.eXe.EXE")),
            ("tool.unknown", ".CMD;.EXE", ("tool.unknown.CMD", "tool.unknown.EXE")),
            ("tool", ".CMD.;.EXE;;", ("tool.CMD", "tool.EXE")),
            ("tool", ";", ()),
        ],
    )
    def test_windows_candidate_order_matches_native_which_rules(self, command, pathext, expected):
        assert subprocess_utils._windows_executable_names(command, pathext) == expected

    @pytest.mark.parametrize("pathext", [None, ""])
    def test_windows_absent_or_empty_pathext_uses_standard_default(self, pathext):
        assert subprocess_utils._windows_executable_names("tool", pathext) == (
            "tool.COM",
            "tool.EXE",
            "tool.BAT",
            "tool.CMD",
            "tool.VBS",
            "tool.JS",
            "tool.WS",
            "tool.MSC",
        )

    def test_windows_lookup_prefers_known_direct_name_then_ordered_fallbacks(self, tmp_path):
        direct = tmp_path / "tool.EXE"
        first, second = tmp_path / "tool.EXE.CMD", tmp_path / "tool.EXE.EXE"
        for candidate in (direct, first, second):
            candidate.write_bytes(b"executable fixture")
            candidate.chmod(0o755)
        assert subprocess_utils._find_windows_executable(direct, ".CMD;.EXE") == str(direct)
        direct.unlink()
        assert subprocess_utils._find_windows_executable(direct, ".CMD;.EXE") == str(first)
        first.unlink()
        # A directory must not hide a later accessible executable candidate.
        first.mkdir()
        assert subprocess_utils._find_windows_executable(direct, ".CMD;.EXE") == str(second)

    def test_windows_lookup_rejects_a_direct_name_outside_supplied_pathext(self, tmp_path):
        direct = tmp_path / "tool.EXE"
        direct.write_bytes(b"executable fixture")
        direct.chmod(0o755)
        assert subprocess_utils._find_windows_executable(direct, ".CUSTOM") is None

    @pytest.mark.skipif(sys.platform != "win32", reason="native Windows environment and filesystem rules")
    @pytest.mark.parametrize("path_key,extension_key", [("PATH", "PATHEXT"), ("Path", "PathExt"), ("path", "pathext")])
    def test_native_windows_resolution_uses_replacement_path_and_pathext(self, tmp_path, path_key, extension_key):
        root = tmp_path / "selected cwd"
        tools = root / "tools"
        tools.mkdir(parents=True)
        first, second = tools / "probe.RRTFIRST", tools / "probe.RRTSECOND"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        # The parent process's cwd contains a same-named decoy.
        (tmp_path / second.name).write_bytes(b"parent cwd decoy")
        supplied = {path_key: "tools", extension_key: ".RRTSECOND;.RRTFIRST"}
        assert resolve_executable("probe", cwd=root, env=supplied) == second
        assert resolve_executable(Path("tools/probe"), cwd=root, env=supplied) == second
        assert resolve_executable("tools/probe", cwd=root, env=supplied) == second
        assert resolve_executable(first.name, cwd=root, env=supplied) == first
        with pytest.raises(ExecutableNotFoundError):
            resolve_executable(Path("probe"), cwd=root, env=supplied)
        with pytest.raises(ExecutableNotFoundError):
            resolve_executable("probe", cwd=root, env={path_key: "tools", extension_key: ".UNAVAILABLE"})
        assert supplied == {path_key: "tools", extension_key: ".RRTSECOND;.RRTFIRST"}


class TestRunGitCommand:
    def test_git_version(self) -> None:
        """Test basic git command execution."""
        result = run_git_command(["--version"])
        assert result.returncode == 0
        assert "git version" in result.stdout.lower()
        assert isinstance(result.stdout, str)

    @pytest.mark.parametrize("options", [{}, {"check": True}], ids=["default-check", "explicit-check"])
    def test_git_command_failure_handling(self, options) -> None:
        """Failed native Git commands raise under both default and explicit checking."""
        with pytest.raises(subprocess.CalledProcessError):
            run_git_command(["invalid-git-subcommand-xyz"], **options)

    def test_git_command_no_failure_with_check_false(self) -> None:
        """Test that failed git commands don't raise when check=False."""
        result = run_git_command(["invalid-git-subcommand-xyz"], check=False)
        assert result.returncode != 0
        assert isinstance(result.stdout, str)


@pytest.mark.skipif(shutil.which("cargo") is None, reason="cargo not installed in PATH")
class TestRunCargoCommand:
    def test_cargo_version(self) -> None:
        """Test basic cargo command execution."""
        result = run_cargo_command(["--version"])
        assert result.returncode == 0
        assert "cargo" in result.stdout.lower()
        assert isinstance(result.stdout, str)

    def test_cargo_command_with_custom_params(self) -> None:
        """Test cargo command with custom parameters."""
        result = run_cargo_command(["check", "--dry-run"], check=False)
        assert isinstance(result.returncode, int)
        assert isinstance(result.stdout, str)


class TestRunSafeCommand:
    def test_default_command_preserves_literal_arguments(self) -> None:
        args = ["hello world", "$HOME"]
        result = run_safe_command(sys.executable, ["-c", "import sys; print(*sys.argv[1:], sep='\\n')", *args])
        assert result.returncode == 0
        assert isinstance(result.stdout, str)
        assert result.stdout.splitlines() == args

    def test_custom_check_parameter(self) -> None:
        """Test overriding check parameter."""
        result = run_safe_command("git", ["invalid-git-subcommand-xyz"], check=False)
        assert result.returncode != 0

    def test_custom_capture_output_parameter(self) -> None:
        """Test overriding capture_output parameter."""
        result = run_safe_command(sys.executable, ["-c", "import sys; print(sys.argv[1])", "no capture"], capture_output=False)
        assert result.stdout is None

    def test_enforces_text_with_custom_options(self) -> None:
        result = run_safe_command(sys.executable, ["-c", "print('multi param test')"], text=False, check=False, capture_output=True, timeout=10)
        assert isinstance(result.stdout, str)
        assert result.returncode == 0
        assert result.stdout.strip() == "multi param test"

    def test_nonexistent_command_raises_error(self) -> None:
        """Test that nonexistent commands raise ExecutableNotFoundError."""
        with pytest.raises(ExecutableNotFoundError):
            run_safe_command("definitely-nonexistent-command", ["arg"])


@pytest.mark.parametrize(
    ("run", "command", "args", "options", "status"),
    [
        pytest.param(run_git_command, "git", ["status", "--short"], {}, 0, id="git-defaults"),
        pytest.param(run_git_command, "git", ["bad-subcommand"], {"check": False, "timeout": 10}, 1, id="git-overrides"),
        pytest.param(run_cargo_command, "cargo", ["--version"], {}, 0, id="cargo"),
        pytest.param(run_safe_command, "gnuplot", ["--version"], {}, 0, id="arbitrary-defaults"),
        pytest.param(run_safe_command, "ruff", ["check", "-"], {"input": "value = 1\n", "timeout": 30}, 0, id="arbitrary-input"),
        pytest.param(run_safe_command, "ruff", ["check"], {"timeout": 12.5}, 0, id="fractional-timeout"),
        pytest.param(run_safe_command, "ruff", ["check"], {"timeout": 1800}, 0, id="longer-than-default"),
        pytest.param(
            run_safe_command,
            "ruff",
            ["check"],
            {"capture_output": False, "text": False, "check": False, "timeout": 30, "encoding": "latin-1"},
            0,
            id="force-text",
        ),
    ],
)
def test_command_wrappers_resolve_and_forward_options(tmp_path, monkeypatch, run, command, args, options, status):
    binary = tmp_path / "bin" / command
    resolve = Recorder(returns(binary))
    result = subprocess.CompletedProcess([str(binary), *args], status, stdout="ok\n" if not status else "", stderr="bad" if status else "")
    execute = Recorder(returns(result))
    monkeypatch.setattr(subprocess_utils, "resolve_executable", resolve)
    monkeypatch.setattr(subprocess, "run", execute)

    cwd = tmp_path if command == "git" else None
    positional = (command, args) if run is run_safe_command else (args,)
    actual = run(*positional, cwd=cwd, **options)
    assert (actual.returncode, actual.stdout, actual.stderr) == (status, result.stdout, result.stderr)
    assert resolve.calls == [expected_call(command, cwd=cwd, env=None)]
    defaults = {"capture_output": True, "check": True, "encoding": "utf-8", "timeout": DEFAULT_COMMAND_TIMEOUT_SECONDS}
    assert execute.calls == [expected_call([str(binary), *args], cwd=cwd, **(defaults | options | {"text": True}))]
    assert math.isfinite(execute.calls[0].kwargs["timeout"])


class TestSecurityFeatures:
    @pytest.mark.skipif(shutil.which("git") is None, reason="git not installed in PATH")
    def test_check_parameter_security_default(self) -> None:
        """Test that check=True is the default for security."""
        with pytest.raises(subprocess.CalledProcessError):
            run_safe_command("git", ["invalid-git-subcommand-xyz"])

    @pytest.mark.parametrize(
        ("function", "args", "key", "value"),
        [
            (run_git_command, (["status"],), "shell", True),
            (run_git_command, (["status"],), "executable", "/malicious/fake/git"),
            (run_cargo_command, (["--version"],), "executable", "/malicious/fake/cargo"),
            (run_safe_command, ("echo", ["test"]), "executable", "/malicious/fake/command"),
            (run_git_command_with_input, (["hash-object", "--stdin"], "test content"), "executable", "/malicious/fake/git"),
            (run_git_command_with_input, (["hash-object", "--stdin"], "test content"), "input", "replacement"),
            (run_git_command_with_input, (["hash-object", "--stdin"], "test content"), "stdin", subprocess.PIPE),
        ],
        ids=["git-shell", "git-executable", "cargo-executable", "safe-executable", "stdin-executable", "stdin-input", "stdin-stream"],
    )
    def test_rejects_overrides_before_launch(self, function, args, key, value, monkeypatch) -> None:
        execute = Recorder()
        monkeypatch.setattr(subprocess_utils, "resolve_executable", returns("/usr/bin/selected"))
        monkeypatch.setattr(subprocess, "run", execute)
        forbidden = "shell=True" if key == "shell" else f"Overriding '{key}'"
        with pytest.raises(ValueError, match=f"{forbidden} is not allowed in {function.__name__}"):
            function(*args, **{key: value})
        assert execute.calls == []

    @pytest.mark.parametrize(
        ("run_options", "expected_encoding", "expected_errors"),
        [
            ({}, "utf-8", "strict"),
            ({"encoding": "", "errors": ""}, "utf-8", "strict"),
            ({"encoding": "ascii", "errors": "backslashreplace"}, "ascii", "backslashreplace"),
        ],
    )
    def test_run_git_command_with_input_forwards_resolved_codec_options(
        self, monkeypatch: pytest.MonkeyPatch, run_options: dict[str, Any], expected_encoding: str, expected_errors: str
    ) -> None:
        """Resolved codec options govern both input encoding and subprocess output."""
        observed: dict[str, object] = {}

        def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            observed["payload"] = kwargs["input"]
            assert kwargs["text"] is False
            assert "encoding" not in kwargs
            return subprocess.CompletedProcess(args, 0, "café".encode(expected_encoding, expected_errors), b"")

        monkeypatch.setattr("research_repo_tools.process.resolve_executable", lambda _command, **kwargs: "git")
        monkeypatch.setattr("subprocess.run", fake_run)
        result = run_git_command_with_input(["hash-object", "--stdin"], "café", **run_options)
        assert result.stdout == "café".encode(expected_encoding, expected_errors).decode(expected_encoding, expected_errors)
        assert observed == {"payload": "café".encode(expected_encoding, expected_errors)}


class TestFormatExceptionDiagnostics:
    def test_preserves_nested_subprocess_output(self) -> None:
        failure = subprocess_utils.subprocess.CalledProcessError(128, ["git", "tag", "v1.2.3"], output="tag stdout", stderr="tag rejected by hook")
        error = ExceptionGroup("publication and rollback failed", [failure, OSError("rollback target unavailable")])
        rendered = format_exception_diagnostics(error)
        assert "publication and rollback failed (2 sub-exceptions)" in rendered
        assert "git tag v1.2.3" in rendered
        assert "tag stdout" in rendered
        assert "tag rejected by hook" in rendered
        assert "rollback target unavailable" in rendered


class TestRunGitCommandWithInput:
    @pytest.mark.parametrize(
        ("payload", "expected"),
        [("hello\n", "ce013625030ba8dba906f756967f9e9ca394464a"), (b"test content", "08cf6101416f0ce0dda3c80e627f333854c4085c")],
        ids=["text", "bytes"],
    )
    def test_passes_stdin_data(self, tmp_path, monkeypatch, payload, expected) -> None:
        """Match Git's SHA-1 blob identity for the exact input bytes outside a repository."""
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
        monkeypatch.setenv("GIT_DEFAULT_HASH", "sha1")
        result = run_git_command_with_input(["hash-object", "--stdin"], input_data=payload, cwd=tmp_path)
        assert result.returncode == 0
        assert result.stdout == expected + "\n"
        assert result.stderr == ""

    @pytest.mark.parametrize(
        ("args", "contents", "expected"),
        [
            pytest.param(["tag", "-a", "v1.0.0", "-F", "-"], "tag body\n", b"tag body\n", id="text"),
            pytest.param(["apply", "--binary"], b"line\r\n\x00\xff", b"line\r\n\x00\xff", id="bytes"),
        ],
    )
    def test_input_forwarded_without_newline_or_encoding_changes(self, args: list[str], contents: str | bytes, expected: bytes) -> None:
        with (
            substitute("research_repo_tools.process.resolve_executable", Recorder(returns("/usr/bin/git"))) as mock_executable,
            substitute("research_repo_tools.process.subprocess.run", Recorder(returns(subprocess.CompletedProcess(["git"], 0, b"", b"")))) as mock_run,
        ):
            run_git_command_with_input(args, input_data=contents)
        assert mock_executable.calls == [expected_call("git", cwd=None, env=None)]
        assert len(mock_run.calls) == 1
        _args, kwargs = mock_run.calls[-1]
        assert kwargs["input"] == expected
        assert "stdin" not in kwargs
        assert kwargs["text"] is False

    @pytest.mark.parametrize(
        "contents",
        ["", "line\n", "line\r\n", "line\r", "line é\nsecond\r\nlast\r\x00", b"line\r\n", b"byte\xe9\r\n\x00"],
        ids=["empty", "lf", "crlf", "cr", "mixed-unicode", "bytes-crlf", "raw-bytes"],
    )
    def test_preserves_stdin_bytes_with_windows_text_pipes(self, monkeypatch: pytest.MonkeyPatch, contents: str | bytes) -> None:
        monkeypatch.setattr(subprocess_utils, "resolve_executable", lambda _command, **kwargs: "/tools/git")

        def windows_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            payload = kwargs["input"]
            text_mode = kwargs.get("text") or kwargs.get("encoding") or kwargs.get("universal_newlines")
            if text_mode:
                with io.BytesIO() as buffer, io.TextIOWrapper(buffer, encoding="utf-8", newline="\r\n", write_through=True) as pipe:
                    pipe.write(payload)
                    payload = buffer.getvalue()
            output = payload.hex() + "\n"
            return subprocess.CompletedProcess(args, 0, output if text_mode else output.encode(), "" if text_mode else b"")

        monkeypatch.setattr(subprocess_utils.subprocess, "run", windows_run)
        result = run_git_command_with_input(["--no-pager", "hash-object", "--stdin"], contents)
        assert result.returncode == 0
        expected = contents.encode("utf-8") if isinstance(contents, str) else contents
        assert result.stdout == expected.hex() + "\n"
        assert result.stderr == ""

    @pytest.mark.parametrize(
        "contents",
        ["", "line\n", "line\r\n", "line\r", "line é\nsecond\r\nlast\r\x00", b"line\r\n", b"byte\xe9\r\n\x00"],
        ids=["empty", "lf", "crlf", "cr", "mixed-unicode", "bytes-crlf", "raw-bytes"],
    )
    def test_hashes_the_same_bytes_as_a_literal_file(self, tmp_path: Path, contents: str | bytes) -> None:
        if shutil.which("git") is None:
            pytest.skip("git is required to compare stdin with file hashing")
        source = tmp_path / "payload.txt"
        source.write_bytes(contents.encode("utf-8") if isinstance(contents, str) else contents)
        expected = run_git_command(["--no-pager", "hash-object", "--no-filters", str(source)], cwd=tmp_path, timeout=30)
        actual = run_git_command_with_input(["--no-pager", "hash-object", "--no-filters", "--stdin"], contents, cwd=tmp_path, timeout=30)
        assert actual.returncode == 0
        assert actual.stdout == expected.stdout
        assert actual.stderr == ""

    def test_passes_stdin_to_git(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        calls: dict[str, Any] = {}
        monkeypatch.setattr(subprocess_utils, "resolve_executable", lambda _command, **kwargs: "/usr/bin/git")

        def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            calls["args"] = args
            calls["kwargs"] = kwargs
            return subprocess.CompletedProcess(args, 0, stdout=b"hash\r\n", stderr=b"notice\rnext\r\n")

        monkeypatch.setattr(subprocess_utils.subprocess, "run", fake_run)
        result = run_git_command_with_input(["hash-object", "--stdin"], "content", cwd=tmp_path)
        assert result.stdout == "hash\n"
        assert result.stderr == "notice\nnext\n"
        assert calls["args"] == ["/usr/bin/git", "hash-object", "--stdin"]
        assert calls["kwargs"]["cwd"] == tmp_path
        assert calls["kwargs"]["input"] == b"content"
        assert calls["kwargs"]["text"] is False
        assert "encoding" not in calls["kwargs"]

    @pytest.mark.parametrize("check", [True, False])
    def test_failed_command_preserves_text_diagnostics(self, monkeypatch: pytest.MonkeyPatch, check: bool) -> None:
        monkeypatch.setattr(subprocess_utils, "resolve_executable", lambda _command, **kwargs: "/tools/git")
        monkeypatch.setattr(subprocess_utils.subprocess, "run", lambda args, **_kwargs: subprocess.CompletedProcess(args, 7, b"partial\r\n", b"failed\r\n"))
        if check:
            with pytest.raises(subprocess.CalledProcessError) as raised:
                run_git_command_with_input(["--no-pager", "hash-object", "--stdin"], "content", check=True)
            outcome = raised.value
            assert outcome.cmd == ["/tools/git", "--no-pager", "hash-object", "--stdin"]
        else:
            outcome = run_git_command_with_input(["--no-pager", "hash-object", "--stdin"], "content", check=False)
        assert outcome.returncode == 7
        assert outcome.stdout == "partial\n"
        assert outcome.stderr == "failed\n"

    @pytest.mark.parametrize(("encoding", "errors", "encoded"), [("latin-1", "strict", b"line \xe9\r\n"), ("ascii", "replace", b"line ?\r\n")])
    def test_honors_encoding_and_error_policy_without_newline_translation(
        self, monkeypatch: pytest.MonkeyPatch, encoding: str, errors: str, encoded: bytes
    ) -> None:
        monkeypatch.setattr(subprocess_utils, "resolve_executable", lambda _command, **kwargs: "/tools/git")

        def echo(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            assert kwargs["input"] == encoded
            assert kwargs["text"] is False
            assert "encoding" not in kwargs
            assert "errors" not in kwargs
            assert "universal_newlines" not in kwargs
            return subprocess.CompletedProcess(args, 0, kwargs["input"], b"")

        monkeypatch.setattr(subprocess_utils.subprocess, "run", echo)
        result = run_git_command_with_input([], "line é\r\n", encoding=encoding, errors=errors, universal_newlines=True)
        assert result.stdout == encoded.decode(encoding).replace("\r\n", "\n")

    def test_allows_uncaptured_output(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(subprocess_utils, "resolve_executable", lambda _command, **kwargs: "/tools/git")

        def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            assert kwargs["capture_output"] is False
            return subprocess.CompletedProcess(args, 0)

        monkeypatch.setattr(subprocess_utils.subprocess, "run", run)
        result = run_git_command_with_input([], "content", capture_output=False)
        assert_type(result.stdout, str | None)
        assert result.returncode == 0
        assert result.stdout is None
        assert result.stderr is None

    def test_preserves_timeout_and_partial_output(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(subprocess_utils, "resolve_executable", lambda _command, **kwargs: "/tools/git")
        timeout = subprocess.TimeoutExpired(["/tools/git"], 3, output=b"partial\r\n", stderr=b"diagnostic\r\n")

        def run(_args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
            assert kwargs["timeout"] == 3
            raise timeout

        monkeypatch.setattr(subprocess_utils.subprocess, "run", run)
        with pytest.raises(subprocess.TimeoutExpired) as raised:
            run_git_command_with_input([], "content", timeout=3)
        assert raised.value is timeout
        assert raised.value.output == b"partial\r\n"
        assert raised.value.stderr == b"diagnostic\r\n"


class TestAdditionalHelpers:
    def test_cpu_description_uses_macos_brand_and_architecture(self) -> None:
        result = subprocess_utils.subprocess.CompletedProcess(args=["sysctl"], returncode=0, stdout="Apple M4 Pro\n", stderr="")
        with (
            attribute(subprocess_utils, "_host_system_machine", returns(("Darwin", "arm64"))),
            substitute("research_repo_tools.process.run_command", Recorder(returns(result))) as probe,
        ):
            cwd = Path("working-directory")
            env = {"PATH": "selected-tools"}
            assert cpu_description(cwd=cwd, env=env, timeout=7) == "Apple M4 Pro (arm64)"
            assert probe.calls == [expected_call("sysctl", ["-n", "machdep.cpu.brand_string"], cwd=cwd, env=env, timeout=7)]
