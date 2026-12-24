"""Public Cargo/process contracts, also executed from wheel and sdist installs."""

import os
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import nullcontext
from typing import Any

import pytest

from research_repo_tools.cargo_examples import discover_examples, run_examples
from research_repo_tools.process import run_command, run_command_live
from tests.doubles import Recorder, substitute
from tests.fixture_environment import pytest_environment
from tests.fixtures import FIXTURES
from tests.fixtures.process_command import COMMAND
from tests.fixtures.process_stream import wait_for_signal

both_streams = pytest.mark.parametrize("stream", ("stdout", "stderr"))
# The timeout contract covers the direct child. Avoid a Windows venv launcher between us and the workload.
STREAM_PYTHON = getattr(sys, "_base_executable", sys.executable) if os.name == "nt" else sys.executable


def run_stream(*args: str, stream: str = "stdout", markers: tuple[bytes, ...] = (), **options: Any) -> subprocess.CompletedProcess[None]:
    options[f"{stream}_markers"] = markers
    return run_command_live(STREAM_PYTHON, ["-I", "-X", "utf8", str(FIXTURES / "process_stream.py"), *args], **options)


def isolated_deadline():
    stream = os.environ["RRT_TEST_STREAM"]
    buffered = os.environ["RRT_TEST_MODE"] == "buffered"
    if buffered:
        target = getattr(sys, stream)
        fd = target.fileno()
        os.set_blocking(fd, False)
        try:
            while True:
                os.write(fd, b"x" * 4096)
        except BlockingIOError:
            pass
        os.set_blocking(fd, True)
        target.write("caller buffered bytes")
    workload = ("sleep",) if buffered else ("backpressure", stream)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        run_stream(*workload, stream=stream, markers=(b"absent" if buffered else b"x",), timeout=1)
    assert caught.value.timeout == 1 and caught.value.cmd[0] == STREAM_PYTHON
    if buffered:
        # A normal shutdown would try to flush the deliberately full pipe.
        os._exit(0)


def isolated_echo():
    markers = (b"\xc3\xa9\r\nline",) if os.environ["RRT_TEST_MODE"] == "checked" else ()
    result = run_stream("echo", markers=markers)
    assert result.returncode == 0 and result.stdout is None and result.stderr is None


def isolated_live():
    stream = os.environ["RRT_TEST_STREAM"]
    markers = (b"visible", b"finished") if os.environ["RRT_TEST_MODE"] == "checked" else ()
    run_stream("live", stream, "release", timeout=8, stream=stream, markers=markers)


class TestLiveProcess:
    @pytest.fixture
    def pipe_command(self, isolated_command, mode):
        """Give the worker's real pipes to the test, with no pytest terminal output."""

        def command(check, stream="stdout"):
            env = pytest_environment() | {"RRT_TEST_STREAM": stream, "RRT_TEST_MODE": mode}
            return [*isolated_command(check), "-p", "no:terminal", "-s"], env

        return command

    def test_missing_release_signal_terminates_the_probe(self, tmp_path):
        with pytest.raises(TimeoutError, match="missing probe signal"):
            wait_for_signal(tmp_path / "missing", timeout=0.05)

    @pytest.mark.parametrize("mode", ("inherited", "checked"))
    def test_inherited_and_asserted_streams_preserve_exact_bytes_and_stdin(self, pipe_command) -> None:
        payload = b"caf\xc3\xa9\r\nline\n\xff"
        command, env = pipe_command(isolated_echo)
        result = subprocess.run(command, env=env, input=payload, capture_output=True, timeout=20, check=False)
        assert result.returncode == 0, result.stderr
        assert result.stdout == payload
        assert result.stderr == b"err\xff\r\n"

    @both_streams
    @pytest.mark.parametrize("mode", ("inherited", "checked"))
    def test_live_output_arrives_before_child_can_finish(self, tmp_path, pipe_command, stream: str) -> None:
        # The child cannot finish until the observer receives the selected stream.
        release = tmp_path / "release"
        command, env = pipe_command(isolated_live, stream)
        with subprocess.Popen(command, env=env, cwd=tmp_path, stderr=subprocess.PIPE, stdout=subprocess.PIPE) as runner:
            observed: list[bytes] = []
            ready = threading.Event()

            def read_line() -> None:
                pipe = runner.stdout if stream == "stdout" else runner.stderr
                assert pipe is not None
                observed.append(pipe.readline())
                ready.set()

            reader = threading.Thread(target=read_line)
            reader.start()
            try:
                assert ready.wait(12), f"no {stream} before child deadline"
                assert observed == [b"visible\r\n" if os.name == "nt" else b"visible\n"]
                assert runner.poll() is None
                release.touch()
                stdout, stderr = runner.communicate(timeout=12)
                assert runner.returncode == 0, stderr
                assert b"finished" in (stdout if stream == "stdout" else stderr)
            finally:
                release.touch()
                if runner.poll() is None:
                    runner.kill()
                runner.wait(timeout=5)
                reader.join(timeout=5)

    @pytest.fixture
    def emit(self, tmp_path):
        def run(out: bytes, err: bytes, **options):
            (tmp_path / "stdout").write_bytes(out)
            (tmp_path / "stderr").write_bytes(err)
            run_stream("emit", str(tmp_path), timeout=20, **options)

        return run

    def test_markers_span_chunks_without_rewriting_output(self, capfdbinary, emit) -> None:
        payload = b"x" * 65534 + b"boundary\r\n" + b"y" * 65540
        emit(payload, b"", markers=(b"boundary\r\n",))
        assert capfdbinary.readouterr().out == payload

    @both_streams
    def test_failure_precedes_missing_markers_and_preserves_status(self, stream: str) -> None:
        args = ["-I", COMMAND, "exit", "19"]
        options: dict[str, Any] = {f"{stream}_markers": (b"absent",)}
        with pytest.raises(subprocess.CalledProcessError) as caught:
            run_command_live(sys.executable, args, timeout=20, **options)
        error = caught.value
        assert error.returncode == 19 and error.stdout is None and error.stderr is None
        assert error.cmd[0] == sys.executable
        result = run_command_live(sys.executable, args, check=False, timeout=20, **options)
        assert result.returncode == 19 and result.stdout is None and result.stderr is None
        assert result.args[0] == sys.executable

    def test_stderr_cannot_satisfy_a_stdout_marker(self, capfd, emit) -> None:
        with pytest.raises(ValueError, match="missing expected stdout markers"):
            emit(b"", b"stderr only\n", markers=(b"stderr only",))
        output = capfd.readouterr()
        assert output.out == "" and output.err.strip() == "stderr only"

    @both_streams
    def test_timeout_reaps_child_and_cleans_spool(self, stream: str, tmp_path, monkeypatch, launched_processes) -> None:
        # The deadline includes startup, so check process cleanup even if no output arrived.
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        survivor = str(tmp_path / "survived")
        with pytest.raises(subprocess.TimeoutExpired) as caught:
            run_stream("timeout", stream, survivor, stream=stream, markers=(b"absent",), timeout=1)
        assert caught.value.timeout == 1 and getattr(caught.value, stream) is None
        assert all(child.returncode is not None for child in launched_processes), "timeout left a running process"
        (command,) = (child for child in launched_processes if child.args[-1] == survivor)
        assert command.returncode != 0, "timed-out command completed normally"
        assert list(tmp_path.iterdir()) == []

    @both_streams
    def test_invalid_marker_options_never_launch(self, stream: str, subtests) -> None:
        option = f"{stream}_markers"
        for invalid in (b"raw", "text", [b""], [1]):
            with subtests.test(markers=invalid), pytest.raises(TypeError, match=option):
                options: dict[str, Any] = {option: invalid}
                run_command_live("missing-executable", **options)

    @both_streams
    @pytest.mark.parametrize("mode", ("backpressure", "buffered"))
    def test_blocked_output_cannot_bypass_the_deadline(self, pipe_command, mode: str, stream: str) -> None:
        command, env = pipe_command(isolated_deadline, stream)
        with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as runner:
            try:
                # Wait without reading, so a full pipe exercises the deadline.
                runner.wait(timeout=10)
            except subprocess.TimeoutExpired:
                # Drain before reporting failure so the command and child can exit.
                runner.communicate(timeout=10)
                pytest.fail(f"{mode} {stream} bypassed the configured deadline")
            stdout, stderr = runner.communicate(timeout=5)
            assert runner.returncode == 0, (stdout[-2000:], stderr[-2000:])

    @both_streams
    @pytest.mark.parametrize("mode", ("success", "failure", "timeout"))
    def test_descendant_handle_preserves_result_and_eventual_cleanup(self, held_stream, stream: str, mode: str) -> None:
        try:
            result = run_stream("descendant", str(held_stream), stream, mode, b"marker\n".hex(), stream=stream, markers=(b"marker",), timeout=2)
            assert mode == "success" and result.returncode == 0
        except subprocess.CalledProcessError as error:
            assert mode == "failure" and error.returncode == 19
        except subprocess.TimeoutExpired as error:
            assert mode == "timeout" and error.timeout == 2

    @pytest.mark.parametrize(
        ("stdout", "stderr", "missing"),
        [
            ((), (b"boundary\r\n",), None),
            ((b"out\xff\r\n",), (b"boundary\r\n",), None),
            ((b"boundary",), (), "stdout"),
            ((), (b"out",), "stderr"),
            ((), (b"absent",), "stderr"),
        ],
    )
    def test_separate_stream_markers_large_chunks_and_exact_bytes(self, capfdbinary, emit, stdout, stderr, missing) -> None:
        payload = b"out\xff\r\n", b"x" * 65534 + b"boundary\r\n" + b"y" * 1000000
        with pytest.raises(ValueError, match=f"missing expected {missing} markers") if missing else nullcontext():
            emit(*payload, markers=stdout, stderr_markers=stderr)
        assert capfdbinary.readouterr() == payload


class TestNativeCargo:
    @pytest.fixture(autouse=True)
    def prepare_native_cargo(self, cargo_project) -> None:
        self.root = cargo_project
        self.write(
            "Cargo.toml",
            '[package]\nname="example-fixture"\nversion="0.0.0"\nedition="2021"\n'
            '[features]\ndefault=["ordinary"]\nordinary=[]\ndiagnostics=[]\ngated=[]\n'
            '[profile.release]\ntrim-paths="all"\n'
            '[[example]]\nname="diagnostics"\npath="programs/diagnostics.rs"\n'
            '[[example]]\nname="gated"\nrequired-features=["gated"]\n',
        )
        self.write("src/lib.rs", "")
        self.write("example.log", "")
        self.write(".cargo/config.toml", '[build]\ntarget-dir="custom target"\n')
        for name in ("examples/nested/main.rs", "programs/diagnostics.rs", "examples/gated.rs", "examples/flat.rs"):
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(FIXTURES / "rust/cargo_example.rs", target)
        run_command("cargo", ["generate-lockfile", "--offline"], cwd=self.root)

    def write(self, name: str, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def run_and_capture_builds(self) -> list[list[str]]:
        with substitute("subprocess.run", Recorder(subprocess.run)) as execute:
            run_examples(self.root, "examples.toml")
        commands = (call.args[0] for call in execute.calls)
        return [command for command in commands if command[1:2] == ["build"]]

    @pytest.mark.parametrize("profile", ["dev", "release"])
    def test_native_discovery_feature_builds_and_actual_artifact_paths(self, profile: str) -> None:
        examples = discover_examples(self.root)
        assert [item.name for item in examples] == ["diagnostics", "flat", "gated", "nested"]
        by_name = {item.name: item for item in examples}
        assert by_name["nested"].source == self.root / "examples/nested/main.rs"
        assert by_name["diagnostics"].source == self.root / "programs/diagnostics.rs"
        assert by_name["gated"].required_features == ("gated",)
        self.write(
            "examples.toml",
            f'schema=1\nprofile="{profile}"\n[examples.flat]\nargs=["a b; $(literal)", "", "café"]\nexpect=["ordinary café"]\n'
            '[examples.nested]\nexpect=["nested"]\n'
            '[examples.diagnostics]\nfeatures=["diagnostics"]\nexpect=["real diagnostics"]\n'
            '[examples.gated]\nfeatures=["gated"]\nno-default-features=true\nexpect=["gated"]\n',
        )
        builds = self.run_and_capture_builds()
        assert len(builds) == 3
        assert all(command[command.index("--profile") + 1] == profile for command in builds)
        assert sum("--examples" in command for command in builds) == 1
        assert "--features" not in builds[0]
        assert (self.root / "flat-ran").read_text(encoding="utf-8") == "a b; $(literal)||café"
        assert (self.root / "diagnostics-ran").read_text(encoding="utf-8") == "real diagnostics"
        assert (self.root / "nested-ran").is_file()
        assert (self.root / "gated-ran").is_file()
        assert (self.root / "custom target").is_dir()
        assert not (self.root / "target").exists()

    def run_cli(self, policy: str) -> subprocess.CompletedProcess[str]:
        self.write("examples.toml", f'schema=1\nprofile="dev"\ninclude=["flat","nested"]\n[examples.flat]\n{policy}\n')
        # The watchdog includes a cold Cargo build. Individual examples have a separate timeout.
        return run_command(
            sys.executable,
            ["-I", "-X", "utf8", "-m", "research_repo_tools", "--root", str(self.root), "validation", "cargo-examples", "examples.toml"],
            cwd=self.root,
            check=False,
            timeout=300,
        )

    def assert_cli_failure(self, policy: str, message: str) -> None:
        result = self.run_cli(policy)
        assert result.returncode == 1, result.stderr[-2000:]
        assert message in result.stderr
        assert "Traceback" not in result.stderr
        assert not (self.root / "nested-ran").exists()
        assert not (self.root / "survived").exists()

    def test_cli_exit_timeout_and_assertion_failures_remain_failures(self, subtests) -> None:
        for policy, message in (
            ('args=["fail"]', "exit status 23"),
            ('args=["wait"]\ntimeout=1', "timed out"),
            ('expect=["consumer-owned missing assertion"]', "missing expected stdout markers"),
        ):
            with subtests.test(policy=policy):
                self.assert_cli_failure(policy, message)

    def test_real_cargo_stderr_contract_and_failures(self, subtests) -> None:
        payload = "x" * 65534 + "marker\r\n" + "y" * 1_000_000
        self.write("example.log", payload)
        result = self.run_cli('expect-stderr=["marker\\r\\n"]\nargs=["a b; $(literal)","","café"]')
        assert result.returncode == 0, result.stderr[-2000:]
        assert (self.root / "flat-ran").read_text(encoding="utf-8") == "a b; $(literal)||café"
        assert payload in result.stderr
        (self.root / "nested-ran").unlink()

        for policy, expected in (
            ('expect=["marker"]', "missing expected stdout markers"),
            ('expect-stderr=["marker"]\nargs=["stdout"]', "missing expected stderr markers"),
            ('expect-stderr=["absent"]', "missing expected stderr markers"),
            ('expect-stderr=["absent"]\nargs=["fail"]', "exit status 23"),
            ('expect-stderr=["absent"]\nargs=["wait"]\ntimeout=1', "timed out"),
        ):
            with subtests.test(policy=policy):
                self.assert_cli_failure(policy, expected)

    def test_feature_only_selection_omits_ordinary_build_and_excluded_targets(self) -> None:
        self.write(
            "examples.toml",
            'schema=1\nprofile="dev"\ninclude=["diagnostics","gated"]\nexclude=["diagnostics"]\n'
            '[examples.gated]\nfeatures=["gated"]\nno-default-features=true\nexpect=["gated"]\n',
        )
        builds = self.run_and_capture_builds()
        assert len(builds) == 1
        assert "--examples" not in builds[0]
        assert builds[0][builds[0].index("--example") + 1] == "gated"
        assert (self.root / "gated-ran").is_file()
        for name in ("flat", "nested", "diagnostics"):
            assert not (self.root / f"{name}-ran").exists()

    def test_missing_required_feature_artifact_fails_before_execution(self) -> None:
        self.write("examples.toml", 'schema=1\nprofile="dev"\ninclude=["flat","gated"]\n')
        with pytest.raises(ValueError, match="omitted executable.*gated"):
            run_examples(self.root, "examples.toml")
        assert not (self.root / "flat-ran").exists()
