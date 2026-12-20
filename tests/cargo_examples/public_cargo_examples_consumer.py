"""Public Cargo/process contracts, also executed from wheel and sdist installs."""

import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from research_repo_tools.cargo_examples import discover_examples, run_examples
from research_repo_tools.process import run_command
from tests.doubles import Recorder, substitute, temporary_mapping
from tests.fixture_environment import cargo_environment


def wait_for_signal(path: Path, *, timeout: float = 12) -> str:
    """Give each child its own exit path if the parent fails before signalling."""
    return (
        f"deadline = time.monotonic() + {timeout!r}\n"
        f"while not pathlib.Path({str(path)!r}).exists():\n"
        "    if time.monotonic() >= deadline: raise TimeoutError('missing probe signal')\n"
        "    time.sleep(0.01)\n"
    )


class TestLiveProcess:
    def test_missing_release_signal_terminates_the_probe(self, tmp_path):
        result = self.probe("import pathlib,time\n" + wait_for_signal(tmp_path / "missing", timeout=0.05))
        assert result.returncode != 0 and b"TimeoutError: missing probe signal" in result.stderr

    def probe(self, body: str, *, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", body], input=stdin, capture_output=True, timeout=20, check=False)

    def timeout_probe(self, body: str, survivor: Path) -> subprocess.CompletedProcess[bytes]:
        """Observe the actual command's exit and every forwarder's cleanup at the timeout boundary."""
        # The deadline includes interpreter and forwarder startup, so output may
        # not arrive before timeout. Observe actual process cleanup instead.
        return self.probe(
            "import subprocess\npopen = subprocess.Popen\nspawned = []\n"
            "def track(*args, **kwargs):\n"
            " child = popen(*args, **kwargs)\n spawned.append(child)\n return child\n"
            "subprocess.Popen = track\n" + body + "assert spawned, 'command was never launched'\n"
            "assert all(child.returncode is not None for child in spawned), 'timeout left a running process'\n"
            + f"command, = (child for child in spawned if child.args[-1] == {str(survivor)!r})\n"
            "assert command.returncode != 0, 'timed-out command completed normally'\n"
        )

    def test_inherited_and_asserted_streams_preserve_exact_bytes_and_stdin(self, subtests) -> None:
        payload = b"caf\xc3\xa9\r\nline\n\xff"
        child = "import sys; data=sys.stdin.buffer.read(); sys.stdout.buffer.write(data); sys.stderr.buffer.write(b'err\\xff\\r\\n')"
        for markers in ((), (b"\xc3\xa9\r\nline",)):
            with subtests.test(markers=markers):
                result = self.probe(
                    "import sys\nfrom research_repo_tools.process import run_command_live\n"
                    f"r=run_command_live(sys.executable, ['-I','-X','utf8','-c',{child!r}], stdout_markers={markers!r})\n"
                    "assert r.returncode == 0 and r.stdout is None and r.stderr is None\n",
                    stdin=payload,
                )
                assert result.returncode == 0, result.stderr
                assert result.stdout == payload
                assert result.stderr == b"err\xff\r\n"

    def assert_live_output(self, subtests, stream: str) -> None:
        # A handshake proves liveness without guessing how quickly a host starts
        # Python. The child cannot finish until the observer receives the selected stream.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = root / "release"
            child = (
                f"import pathlib,sys,time\nprint('visible',file=sys.{stream},flush=True)\n"
                + wait_for_signal(release)
                + f"print('finished',file=sys.{stream},flush=True)\n"
            )
            for markers in ((), (b"visible", b"finished")):
                with subtests.test(markers=markers):
                    release.unlink(missing_ok=True)
                    body = (
                        "import sys\nfrom research_repo_tools.process import run_command_live\n"
                        f"run_command_live(sys.executable,['-I','-c',{child!r},{str(release)!r}],timeout=8,{stream}_markers={markers!r})"
                    )
                    with subprocess.Popen([sys.executable, "-I", "-c", body], stderr=subprocess.PIPE, stdout=subprocess.PIPE) as runner:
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

    def test_live_output_arrives_before_child_can_finish(self, subtests) -> None:
        self.assert_live_output(subtests, "stdout")

    def test_stderr_arrives_before_child_can_finish(self, subtests) -> None:
        self.assert_live_output(subtests, "stderr")

    def test_markers_span_chunks_without_rewriting_output(self) -> None:
        payload = b"x" * 65534 + b"boundary\r\n" + b"y" * 65540
        # Keep the command below Windows' command-line length limit.
        child = "import sys;sys.stdout.buffer.write(b'x'*65534+b'boundary\\r\\n'+b'y'*65540)"
        result = self.probe(
            "import sys\nfrom research_repo_tools.process import run_command_live\n"
            f"run_command_live(sys.executable,['-I','-c',{child!r}],stdout_markers=(b'boundary\\r\\n',))"
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == payload

    def test_failure_precedes_missing_markers_and_preserves_status(self, subtests) -> None:
        for check in (True, False):
            with subtests.test(check=check):
                result = self.probe(
                    "import subprocess,sys\nfrom research_repo_tools.process import run_command_live\n"
                    "try:\n"
                    f" r=run_command_live(sys.executable,['-I','-c','raise SystemExit(19)'],check={check!r},stdout_markers=(b'absent',))\n"
                    f" assert {not check!r}, 'checked failure returned instead of raising'\n"
                    " assert r.returncode == 19 and r.stdout is None and r.stderr is None\n"
                    " assert r.args[0] == sys.executable\n"
                    "except subprocess.CalledProcessError as e:\n"
                    f" assert {check!r}, 'unchecked failure raised'\n"
                    " assert e.returncode == 19 and e.stdout is None and e.stderr is None\n"
                    " assert e.cmd[0] == sys.executable\n"
                )
                assert result.returncode == 0, result.stderr
        result = self.probe(
            "import sys\nfrom research_repo_tools.process import run_command_live\n"
            "run_command_live(sys.executable,['-I','-c',\"print('stderr only',file=__import__('sys').stderr)\"],stdout_markers=(b'stderr only',))"
        )
        assert result.returncode != 0
        assert b"missing expected stdout markers" in result.stderr

    def assert_timeout_cleanup(self, stream: str) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            child = f"import pathlib,sys,time;print('started',file=sys.{stream},flush=True);time.sleep(3);pathlib.Path(sys.argv[1]).touch()"
            body = (
                "import subprocess,sys,tempfile\nfrom research_repo_tools.process import run_command_live\n"
                f"tempfile.tempdir={temporary!r}\n"
                "try:\n"
                f" run_command_live(sys.executable,['-I','-c',{child!r},{str(root / 'survived')!r}],timeout=1,{stream}_markers=(b'absent',))\n"
                f"except subprocess.TimeoutExpired as e:\n assert e.timeout == 1 and e.{stream} is None\n"
                "else: raise AssertionError('timeout was lost')\n"
            )
            result = self.timeout_probe(body, root / "survived")
            assert result.returncode == 0, result.stdout + result.stderr
            assert list(root.iterdir()) == []
            assert not (root / "survived").exists()

    def test_timeout_reaps_child_and_cleans_spool(self) -> None:
        self.assert_timeout_cleanup("stdout")

    def test_stderr_timeout_reaps_child_and_cleans_spool(self) -> None:
        self.assert_timeout_cleanup("stderr")

    def test_invalid_marker_options_never_launch(self) -> None:
        result = self.probe(
            "import sys\nfrom research_repo_tools.process import run_command_live\n"
            "for markers in (b'raw', 'text', [b''], [1]):\n"
            " try: run_command_live('missing-executable',stdout_markers=markers)\n"
            " except TypeError: pass\n"
            " else: raise AssertionError('invalid markers accepted')\n"
        )
        assert result.returncode == 0, result.stderr

    def assert_probe_deadline(self, body: str, failure: str) -> None:
        with subprocess.Popen([sys.executable, "-I", "-c", body], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as runner:
            try:
                # Wait without reading, so a full pipe exercises the deadline.
                runner.wait(timeout=10)
            except subprocess.TimeoutExpired:
                # Drain before reporting failure so the command and child can exit.
                runner.communicate(timeout=10)
                pytest.fail(failure)
            stdout, stderr = runner.communicate(timeout=5)
            assert runner.returncode == 0, (stdout[-2000:], stderr[-2000:])

    def assert_backpressure_deadline(self, stream: str) -> None:
        child = f"import sys,time;sys.{stream}.buffer.write(b'x'*1000000);sys.{stream}.flush();time.sleep(30)"
        body = (
            "import subprocess,sys\nfrom research_repo_tools.process import run_command_live\n"
            "try:\n"
            f" run_command_live(sys.executable,['-I','-c',{child!r}],timeout=1,{stream}_markers=(b'x',))\n"
            "except subprocess.TimeoutExpired as e:\n assert e.timeout == 1 and e.cmd[0] == sys.executable\n"
            "else: raise AssertionError('lost deadline')\n"
        )
        self.assert_probe_deadline(body, f"{stream} backpressure bypassed the configured deadline")

    def test_stdout_backpressure_cannot_block_the_deadline(self) -> None:
        self.assert_backpressure_deadline("stdout")

    def test_stderr_backpressure_cannot_block_the_deadline(self) -> None:
        self.assert_backpressure_deadline("stderr")

    def assert_buffered_caller_deadline(self, stream: str) -> None:
        body = (
            "import os,subprocess,sys\nfrom research_repo_tools.process import run_command_live\n"
            f"stream=sys.{stream}\nfd=stream.fileno()\nos.set_blocking(fd,False)\n"
            "try:\n"
            " while True: os.write(fd,b'x'*4096)\n"
            "except BlockingIOError: pass\n"
            "os.set_blocking(fd,True)\n"
            "stream.write('caller buffered bytes')\n"
            "try:\n"
            f" run_command_live(sys.executable,['-I','-c','import time;time.sleep(30)'],timeout=1,{stream}_markers=(b'absent',))\n"
            "except subprocess.TimeoutExpired as e:\n"
            " assert e.timeout == 1 and e.cmd[0] == sys.executable\n"
            " os._exit(0)\n"
            "os._exit(1)\n"
        )
        self.assert_probe_deadline(body, f"buffered caller {stream} bypassed the configured deadline")

    def test_pending_caller_output_cannot_block_the_deadline(self) -> None:
        self.assert_buffered_caller_deadline("stdout")

    def test_pending_caller_stderr_cannot_block_the_deadline(self) -> None:
        self.assert_buffered_caller_deadline("stderr")

    def assert_descendant_cleanup(self, subtests, stream: str) -> None:
        other_stream = "stderr" if stream == "stdout" else "stdout"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            spools = root / "spools"
            spools.mkdir()
            ready, release, closed = (root / name for name in ("ready", "release", "closed"))
            descendant = (
                "import os,pathlib,sys,time\n"
                f"pathlib.Path({str(ready)!r}).touch()\n" + wait_for_signal(release) + f"os.close(sys.{stream}.fileno())\n"
                f"pathlib.Path({str(closed)!r}).touch()\n"
            )
            for mode in ("success", "failure", "timeout"):
                with subtests.test(mode=mode):
                    for signal in (ready, release, closed):
                        signal.unlink(missing_ok=True)
                    child = (
                        "import pathlib,subprocess,sys,time\n"
                        f"subprocess.Popen([sys.executable,'-I','-c',{descendant!r}],stdin=subprocess.DEVNULL,{other_stream}=subprocess.DEVNULL)\n"
                        + wait_for_signal(ready)
                        + f"print('marker',file=sys.{stream},flush=True)\n"
                        + ("time.sleep(30)\n" if mode == "timeout" else f"raise SystemExit({19 if mode == 'failure' else 0})\n")
                    )
                    body = (
                        "import pathlib,subprocess,sys,tempfile,time\nfrom research_repo_tools.process import run_command_live\n"
                        f"tempfile.tempdir={str(spools)!r}\n"
                        "try:\n"
                        " try:\n"
                        f"  r=run_command_live(sys.executable,['-I','-c',{child!r}],timeout=2,{stream}_markers=(b'marker',))\n"
                        f"  assert {mode == 'success'!r} and r.returncode == 0\n"
                        " except subprocess.CalledProcessError as e:\n"
                        f"  assert {mode == 'failure'!r} and e.returncode == 19\n"
                        " except subprocess.TimeoutExpired as e:\n"
                        f"  assert {mode == 'timeout'!r} and e.timeout == 2\n"
                        f" assert pathlib.Path({str(ready)!r}).exists()\n"
                        f" assert not pathlib.Path({str(closed)!r}).exists()\n"
                        "finally:\n"
                        f" pathlib.Path({str(release)!r}).touch()\n"
                        " deadline=time.monotonic()+8\n"
                        f" while not pathlib.Path({str(closed)!r}).exists() and time.monotonic()<deadline: time.sleep(0.01)\n"
                        f" assert pathlib.Path({str(closed)!r}).exists(), 'descendant did not close {stream}'\n"
                        # Windows venv launchers retain duplicate standard handles
                        # until interpreter exit. Wait for actual spool deletion.
                        f" while any(pathlib.Path({str(spools)!r}).iterdir()) and time.monotonic()<deadline: time.sleep(0.01)\n"
                    )
                    result = self.probe(body)
                    assert result.returncode == 0, (result.stdout, result.stderr)
                    assert list(spools.iterdir()) == []

    def test_descendant_stdout_handle_preserves_result_and_eventual_cleanup(self, subtests) -> None:
        self.assert_descendant_cleanup(subtests, "stdout")

    def test_separate_stream_markers_large_chunks_and_exact_bytes(self, subtests) -> None:
        child = "import sys;sys.stdout.buffer.write(b'out\\xff\\r\\n');sys.stderr.buffer.write(b'x'*65534+b'boundary\\r\\n'+b'y'*1000000)"
        payload = b"x" * 65534 + b"boundary\r\n" + b"y" * 1000000
        for stdout, stderr, success in (
            ((), (b"boundary\r\n",), True),
            ((b"out\xff\r\n",), (b"boundary\r\n",), True),
            ((b"boundary",), (), False),
            ((), (b"out",), False),
            ((), (b"absent",), False),
        ):
            with subtests.test(stdout=stdout, stderr=stderr):
                result = self.probe(
                    "import sys\nfrom research_repo_tools.process import run_command_live\n"
                    + f"run_command_live(sys.executable,['-I','-c',{child!r}],stdout_markers={stdout!r},stderr_markers={stderr!r})"
                )
                assert (result.returncode == 0) == success, result.stderr[-2000:]
                assert result.stdout == b"out\xff\r\n"
                matches = result.stderr == payload if success else result.stderr.startswith(payload)
                detail = ""
                if not matches:
                    offset = next(
                        (index for index, (expected, actual) in enumerate(zip(payload, result.stderr, strict=False)) if expected != actual),
                        min(len(payload), len(result.stderr)),
                    )
                    detail = (
                        f"stderr differs at byte {offset}; returncode={result.returncode}; expected payload bytes={len(payload)}; actual bytes={len(result.stderr)}; "
                        f"prefix={result.stderr[:128]!r}; near mismatch={result.stderr[max(0, offset - 16) : offset + 32]!r}; suffix={result.stderr[-1024:]!r}"
                    )
                assert matches, detail
                if not success:
                    assert b"missing expected" in result.stderr

    def test_stderr_failure_precedence_and_invalid_options(self) -> None:
        for check in (True, False):
            result = self.probe(
                "import subprocess,sys\nfrom research_repo_tools.process import run_command_live\n"
                "try:\n"
                f" r=run_command_live(sys.executable,['-I','-c','raise SystemExit(19)'],check={check!r},stderr_markers=(b'absent',))\n"
                f" assert {not check!r} and r.returncode == 19\n"
                "except subprocess.CalledProcessError as e:\n"
                f" assert {check!r} and e.returncode == 19 and e.stderr is None\n"
            )
            assert result.returncode == 0, result.stderr
        result = self.probe(
            "from research_repo_tools.process import run_command_live\n"
            "for markers in (b'raw', 'text', [b''], [1]):\n"
            " try: run_command_live('missing-executable',stderr_markers=markers)\n"
            " except TypeError: pass\n"
            " else: raise AssertionError('invalid markers accepted')\n"
        )
        assert result.returncode == 0, result.stderr

    def test_descendant_stderr_handle_preserves_result_and_eventual_cleanup(self, subtests) -> None:
        self.assert_descendant_cleanup(subtests, "stderr")


class TestNativeCargo:
    @pytest.fixture(autouse=True)
    def prepare_native_cargo(self, resources) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="cargo-examples-")
        resources.callback(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "consumer café"
        self.root.mkdir()
        self.write(
            "Cargo.toml",
            '[package]\nname="example-fixture"\nversion="0.0.0"\nedition="2021"\n'
            '[features]\ndefault=["ordinary"]\nordinary=[]\ndiagnostics=[]\ngated=[]\n'
            '[[example]]\nname="diagnostics"\npath="programs/diagnostics.rs"\n'
            '[[example]]\nname="gated"\nrequired-features=["gated"]\n',
        )
        self.write("src/lib.rs", "")
        self.write(".cargo/config.toml", '[build]\ntarget-dir="custom target"\n')
        self.write(
            "examples/flat.rs",
            'fn main() { assert!(cfg!(feature="ordinary")); '
            "let args: Vec<String> = std::env::args().skip(1).collect(); "
            'if args.first().map(String::as_str) == Some("fail") { std::process::exit(23); } '
            'if args.first().map(String::as_str) == Some("wait") { std::thread::sleep(std::time::Duration::from_secs(30)); } '
            'std::fs::write("flat-ran", args.join("|" )).unwrap(); println!("ordinary café"); }',
        )
        self.write(
            "examples/nested/main.rs", 'fn main() { assert!(cfg!(feature="ordinary")); std::fs::write("nested-ran", "yes").unwrap(); println!("nested"); }'
        )
        self.write(
            "programs/diagnostics.rs",
            'fn main() { let value = if cfg!(feature="diagnostics") {"real diagnostics"} else {"stub"}; '
            'std::fs::write("diagnostics-ran",value).unwrap(); println!("{}",value); }',
        )
        self.write(
            "examples/gated.rs",
            'fn main() { assert!(!cfg!(feature="ordinary")); assert!(cfg!(feature="gated")); std::fs::write("gated-ran","yes").unwrap(); println!("gated"); }',
        )
        # The fixture owns its Cargo configuration and has no registry dependencies.
        resources.enter_context(temporary_mapping(os.environ, cargo_environment(self.root.parent / "cargo-home"), clear=True))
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

    def test_native_discovery_feature_builds_and_actual_artifact_paths(self) -> None:
        examples = discover_examples(self.root)
        assert [item.name for item in examples] == ["diagnostics", "flat", "gated", "nested"]
        by_name = {item.name: item for item in examples}
        assert by_name["nested"].source == self.root / "examples/nested/main.rs"
        assert by_name["diagnostics"].source == self.root / "programs/diagnostics.rs"
        assert by_name["gated"].required_features == ("gated",)
        self.write(
            "examples.toml",
            'schema=1\nprofile="dev"\n[examples.flat]\nargs=["a b; $(literal)", "", "café"]\nexpect=["ordinary café"]\n'
            '[examples.nested]\nexpect=["nested"]\n'
            '[examples.diagnostics]\nfeatures=["diagnostics"]\nexpect=["real diagnostics"]\n'
            '[examples.gated]\nfeatures=["gated"]\nno-default-features=true\nexpect=["gated"]\n',
        )
        builds = self.run_and_capture_builds()
        assert len(builds) == 3
        assert sum("--examples" in command for command in builds) == 1
        assert "--features" not in builds[0]
        assert (self.root / "flat-ran").read_text(encoding="utf-8") == "a b; $(literal)||café"
        assert (self.root / "diagnostics-ran").read_text(encoding="utf-8") == "real diagnostics"
        assert (self.root / "nested-ran").is_file()
        assert (self.root / "gated-ran").is_file()
        assert (self.root / "custom target").is_dir()
        assert not (self.root / "target").exists()

    def test_cli_exit_timeout_and_assertion_failures_remain_failures(self, subtests) -> None:
        # CLI probes include cold Cargo builds; their five-minute watchdog is
        # separate from the one-second example timeout exercised below.
        for policy, message in (
            ('args=["fail"]', "exit status 23"),
            ('args=["wait"]\ntimeout=1', "timed out"),
            ('expect=["consumer-owned missing assertion"]', "missing expected stdout markers"),
        ):
            with subtests.test(policy=policy):
                self.write("examples.toml", 'schema=1\nprofile="dev"\ninclude=["flat","nested"]\n[examples.flat]\n' + policy + "\n")
                result = run_command(
                    sys.executable,
                    ["-I", "-X", "utf8", "-m", "research_repo_tools", "--root", str(self.root), "validation", "cargo-examples", "examples.toml"],
                    cwd=self.root,
                    check=False,
                    timeout=300,
                )
                assert result.returncode == 1, result.stderr
                assert message in result.stderr
                assert "Traceback" not in result.stderr
                assert not (self.root / "nested-ran").exists()

    def test_real_cargo_stderr_contract_and_failures(self, subtests) -> None:
        self.write(
            "examples/logger.rs",
            "use std::io::Write; fn main() { let args: Vec<String> = std::env::args().skip(1).collect(); "
            'std::fs::write("received",args.join("|")).unwrap(); '
            'let stdout = args.first().map(String::as_str) == Some("stdout"); '
            "let mut out: Box<dyn Write> = if stdout { Box::new(std::io::stdout()) } else { Box::new(std::io::stderr()) }; "
            'out.write_all(&vec![120u8;65534]).unwrap(); out.write_all(b"marker\\r\\n").unwrap(); '
            "out.write_all(&vec![121u8;1000000]).unwrap(); out.flush().unwrap(); "
            'if args.first().map(String::as_str) == Some("fail") { std::process::exit(23); } '
            'if args.first().map(String::as_str) == Some("wait") { std::thread::sleep(std::time::Duration::from_secs(30)); std::fs::write("survived","bad").unwrap(); } }',
        )
        for policy, expected in (
            ('expect-stderr=["marker\\r\\n"]\nargs=["a b; $(literal)","","café"]', None),
            ('expect=["marker"]', "missing expected stdout markers"),
            ('expect-stderr=["marker"]\nargs=["stdout"]', "missing expected stderr markers"),
            ('expect-stderr=["absent"]', "missing expected stderr markers"),
            ('expect-stderr=["absent"]\nargs=["fail"]', "exit status 23"),
            ('expect-stderr=["absent"]\nargs=["wait"]\ntimeout=1', "timed out"),
        ):
            with subtests.test(policy=policy):
                self.write("examples.toml", 'schema=1\nprofile="dev"\ninclude=["logger","nested"]\n[examples.logger]\n' + policy + "\n")
                result = run_command(
                    sys.executable,
                    ["-I", "-X", "utf8", "-m", "research_repo_tools", "--root", str(self.root), "validation", "cargo-examples", "examples.toml"],
                    cwd=self.root,
                    timeout=300,
                    check=False,
                )
                assert result.returncode == (0 if expected is None else 1), result.stderr[-2000:]
                if expected is None:
                    assert (self.root / "received").read_text(encoding="utf-8") == "a b; $(literal)||café"
                    assert "x" * 65534 + "marker\r\n" + "y" * 1000000 in result.stderr
                    (self.root / "nested-ran").unlink()
                else:
                    assert expected in result.stderr
                    assert not (self.root / "nested-ran").exists()
        assert not (self.root / "survived").exists()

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
