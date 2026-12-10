"""Public exploratory timing contracts, run from source and both distributions."""

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from research_repo_tools.command_timing import COMMAND_TIMING_SCHEMA, measure_commands, publish_command_timing, summarize_commands, validate_command_timing
from research_repo_tools.process import run_command


class TestCommandTiming:
    @pytest.fixture(autouse=True)
    def prepare_command_timing(self, resources) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="command timing café ")
        resources.callback(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.script = self.root / "work café.py"
        self.script.write_text(
            "import json,os,pathlib,sys\n"
            "assert sys.argv[2:] == ['a b; $(literal)', '', 'café']\n"
            "assert os.environ['TIMING_VAR'] == 'café'\n"
            "with pathlib.Path('events').open('a',encoding='utf-8',newline='\\n') as f: f.write(json.dumps(sys.argv[1:])+ '\\n')\n",
            encoding="utf-8",
            newline="\n",
        )
        self.declare()

    def command(self, label: str, *, python: str = sys.executable) -> list[str]:
        return [python, "-I", "-X", "utf8", str(self.script), label, "a b; $(literal)", "", "café"]

    def declare(self, *, warmups: int = 1, repeats: int = 3, timeout: float = 5, preflight_python: str = sys.executable) -> None:
        def literal(value):
            return json.dumps(value, ensure_ascii=False)

        (self.root / "timing.toml").write_text(
            f'schema=1\nsources=["work café.py"]\nwarmups={warmups}\nrepeats={repeats}\ntimeout={timeout}\n'
            f"preflight=[{literal(self.command('prepare', python=preflight_python))}]\n"
            '[environment]\nTIMING_VAR="café"\n'
            f"[probes]\npython={literal([sys.executable, '--version'])}\n"
            f'[[cases]]\nid="z-last"\ncommand={literal(self.command("last"))}\n'
            f'[[cases]]\nid="a-first"\ncommand={literal(self.command("first"))}\n',
            encoding="utf-8",
            newline="\n",
        )

    def test_complete_raw_samples_policy_and_provenance(self) -> None:
        payload = measure_commands(self.root, "timing.toml")
        validate_command_timing(payload)
        raw = json.loads(payload)
        assert raw["schema"] == COMMAND_TIMING_SCHEMA
        assert (raw["purpose"], raw["unit"]) == ("exploratory-only", "ns")
        assert len(raw["observations"]) == 9
        assert [row["stage"] for row in raw["observations"]] == ["preflight", "warmup", "sample", "sample", "sample", "warmup", "sample", "sample", "sample"]
        events = [json.loads(line)[0] for line in (self.root / "events").read_text(encoding="utf-8").splitlines()]
        assert events == ["prepare"] + ["first"] * 4 + ["last"] * 4
        for row in raw["observations"]:
            assert type(row["elapsed_ns"]) is int
            assert row["elapsed_ns"] > 0
            assert (row["status"], row["returncode"]) == ("success", 0)
        assert raw["commands"]["case/a-first"]["argv"] == self.command("first")
        assert raw["source"]["work café.py"]["sha256"] == hashlib.sha256(self.script.read_bytes()).hexdigest()
        assert raw["commands"]["case/a-first"]["sha256"] == hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest()
        assert raw["policy"]["environment"] == {"TIMING_VAR": "café"}
        assert raw["timer"]["name"] == "time.perf_counter_ns"
        assert raw["timer"]["monotonic"]
        assert "Python" in __import__("base64").b64decode(raw["tools"]["python"]["stdout_base64"]).decode()
        assert raw["host"]["os"]
        assert raw["runner"]["package_version"]
        assert list(raw) == sorted(raw)
        assert payload == (json.dumps(raw, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2) + "\n").encode()
        with (
            patch.object(Path, "stat", side_effect=AssertionError("offline reader touched filesystem")),
            patch.object(Path, "resolve", side_effect=AssertionError("offline reader resolved source paths")),
        ):
            assert "a-first\t3\t" in summarize_commands(payload)
        # Independent numeric oracle for summary; warmups/preflight are excluded.
        for row in raw["observations"]:
            row["elapsed_ns"] = (row["index"] + 1) * 1000000000
        assert (
            summarize_commands(json.dumps(raw).encode())
            == "Exploratory command timing (wall seconds; no comparability claim)\ncase\tsamples\tmin_s\tmedian_s\tmax_s\na-first\t3\t1.000000000\t2.000000000\t3.000000000\nz-last\t3\t1.000000000\t2.000000000\t3.000000000\n"
        )

    def test_cli_publishes_fresh_report_and_rejects_existing_output(self) -> None:
        command = [
            "-I",
            "-X",
            "utf8",
            "-m",
            "research_repo_tools",
            "--root",
            str(self.root),
            "performance",
            "command-time",
            "timing.toml",
            "--output",
            "results/new café.json",
        ]
        result = run_command(sys.executable, command, cwd=self.root)
        assert "a-first\t3\t" in result.stdout
        output = self.root / "results/new café.json"
        payload, events = output.read_bytes(), (self.root / "events").read_bytes()
        validate_command_timing(payload)
        again = run_command(sys.executable, command, cwd=self.root, check=False)
        assert again.returncode == 1
        assert "already exists" in again.stderr
        assert output.read_bytes() == payload
        assert (self.root / "events").read_bytes() == events
        for name in ("timing.toml", "work café.py", "WORK CAFÉ.PY"):
            with pytest.raises(ValueError):
                publish_command_timing(self.root, "timing.toml", name)

    def test_failed_preflight_warmup_sample_and_probe_never_publish(self, subtests) -> None:
        for stage in ("preflight", "warmup", "sample", "probe"):
            with subtests.test(stage=stage):
                self.declare()
                (self.root / "events").unlink(missing_ok=True)
                source = self.script.read_text(encoding="utf-8")
                # Each child writes an ordinal before failing, independently
                # detecting the requested stage without a mock runner.
                injected = "\ncount=len(pathlib.Path('events').read_text(encoding='utf-8').splitlines())\n"
                ordinal = {"preflight": 1, "warmup": 2, "sample": 3, "probe": 1}[stage]
                injected += f"if count=={ordinal}: raise SystemExit(27)\n"
                self.script.write_text(source + injected, encoding="utf-8", newline="\n")
                if stage == "probe":
                    text = (self.root / "timing.toml").read_text(encoding="utf-8")
                    text = text.replace(
                        json.dumps([sys.executable, "--version"], ensure_ascii=False),
                        json.dumps([sys.executable, "-c", "raise SystemExit(27)"], ensure_ascii=False),
                    )
                    # Probe failure must occur after a successful preflight.
                    self.script.write_text(source, encoding="utf-8", newline="\n")
                    (self.root / "timing.toml").write_text(text, encoding="utf-8", newline="\n")
                with pytest.raises(subprocess.CalledProcessError) as caught:
                    publish_command_timing(self.root, "timing.toml", "result.json")
                assert caught.value.returncode == 27
                assert not (self.root / "result.json").exists()
                self.script.write_text(source, encoding="utf-8", newline="\n")

    def test_timeout_stops_the_preflight_child_before_returning(self) -> None:
        # On Windows the venv launcher creates a second process. Launch the workload directly.
        base_python = sys._base_executable  # ty: ignore[missing-attribute]  CPython's base interpreter behind the venv.
        self.declare(timeout=0.5, preflight_python=base_python)
        self.script.write_bytes(b"import time\ntime.sleep(30)\n")
        launch = subprocess.Popen
        children = []

        def record_child(command, **kwargs):
            child = launch(command, **kwargs)
            children.append(child)
            return child

        try:
            with patch("subprocess.Popen", side_effect=record_child), pytest.raises(subprocess.TimeoutExpired):
                publish_command_timing(self.root, "timing.toml", "result.json")
            (child,) = children
            assert child.args[4:6] == [str(self.script), "prepare"]
            # A live child returns None. The uninterrupted workload exits with zero.
            assert child.poll() not in (None, 0), "timeout did not terminate the preflight workload"
            assert not (self.root / "result.json").exists()
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)

    def test_malformed_and_incomplete_observations_are_rejected_offline(self, subtests) -> None:
        self.declare(warmups=0, repeats=1)
        original = json.loads(measure_commands(self.root, "timing.toml"))
        bad = []
        for field, value in (
            ("elapsed_ns", 0),
            ("elapsed_ns", -1),
            ("elapsed_ns", True),
            ("elapsed_ns", float("nan")),
            ("elapsed_ns", float("inf")),
            ("elapsed_ns", 1.5),
            ("returncode", 2),
            ("returncode", False),
            ("status", "failed"),
            ("command", "case/unknown"),
            ("index", True),
            ("stage", "warmup"),
        ):
            raw = copy.deepcopy(original)
            raw["observations"][-1][field] = value
            bad.append(raw)
        for field, value in (
            ("observations", original["observations"][:-1]),
            ("observations", original["observations"] * 2),
            ("schema", "research-repo-tools/complete-run/v3"),
            ("unit", "s"),
            ("purpose", "release"),
            ("commands", {}),
            ("source", {}),
            ("timer", {}),
            ("tools", {}),
            ("root", "relative"),
            ("execution", {**original["execution"], "shell": 0}),
        ):
            raw = copy.deepcopy(original)
            raw[field] = value
            bad.append(raw)
        for raw in bad:
            with subtests.test(raw=raw):
                with pytest.raises(ValueError):
                    summarize_commands(json.dumps(raw).encode())
        with pytest.raises(ValueError):
            validate_command_timing(b'{"schema":1,"schema":1}')

    def test_summary_keeps_nanoseconds_and_rounds_half_nanoseconds_to_even(self) -> None:
        self.declare(warmups=1, repeats=2)
        report = json.loads(measure_commands(self.root, "timing.toml"))
        values = {
            "case/a-first": (10**20 + 1, 10**20 + 2),
            "case/z-last": (101, 100),
        }
        for row in report["observations"]:
            row["elapsed_ns"] = values[row["command"]][row["index"]] if row["stage"] == "sample" else 10**25
        assert summarize_commands(json.dumps(report).encode()).splitlines()[2:] == [
            "a-first\t2\t100000000000.000000001\t100000000000.000000002\t100000000000.000000002",
            "z-last\t2\t0.000000100\t0.000000100\t0.000000101",
        ]

    def test_native_globs_and_offline_windows_case_matching(self, subtests) -> None:
        self.declare(warmups=0, repeats=1)
        declaration = self.root / "timing.toml"
        pattern = "*.PY" if sys.platform == "win32" else "*.py"
        declaration.write_text(declaration.read_text(encoding="utf-8").replace('["work café.py"]', json.dumps([pattern])), encoding="utf-8", newline="\n")
        raw = json.loads(measure_commands(self.root, "timing.toml"))
        assert "work café.py" in raw["source"]
        assert raw["runner"]["platform"] == sys.platform
        # Deterministic retained-Windows model supplements the native glob run;
        # it never changes this process's OS identity or touches source paths.
        for platform_name, root_path, executable, foreign_path in (
            ("win32", r"C:\study", r"\\tools\bin\python.exe", "/usr/bin/python"),
            ("darwin", "/study", "/usr/bin/python", r"C:\study"),
            ("linux", "/study", "/usr/bin/python", r"C:\study"),
        ):
            raw["runner"]["platform"] = platform_name
            raw["policy"]["sources"] = ["*.PY" if platform_name == "win32" else "*.py"]
            raw["root"] = root_path
            raw["runner"]["executable"] = executable
            for receipt in raw["commands"].values():
                receipt["executable"] = executable
            with patch.object(Path, "stat", side_effect=AssertionError("offline path validation touched filesystem")):
                assert "a-first\t1\t" in summarize_commands(json.dumps(raw).encode())
                for record, key, label in (
                    (raw, "root", "root"),
                    (raw["runner"], "executable", "runner executable"),
                    (raw["commands"]["case/a-first"], "executable", "resolved executable"),
                ):
                    with subtests.test(platform=platform_name, field=label), patch.dict(record, {key: foreign_path}):
                        with pytest.raises(ValueError, match=f"{label} must be a retained absolute native path"):
                            validate_command_timing(json.dumps(raw).encode())
                if platform_name != "win32":
                    raw["policy"]["sources"] = ["*.PY"]
                    with pytest.raises(ValueError, match="omits a declared pattern"):
                        validate_command_timing(json.dumps(raw).encode())

    def test_invalid_clock_observations_never_publish(self, subtests) -> None:
        import research_repo_tools.command_timing as timing

        for readings in ((10, 10), (10, 9), (10, float("nan")), (10, float("inf"))):
            with subtests.test(readings=readings):
                with patch.object(timing.time, "perf_counter_ns", side_effect=readings):
                    with pytest.raises(ValueError):
                        publish_command_timing(self.root, "timing.toml", "result.json")
                assert not (self.root / "result.json").exists()

    def test_competing_report_at_final_publication_survives(self) -> None:
        target = self.root / "result.json"
        before = set(self.root.iterdir())

        def competing_writer() -> None:
            target.write_bytes(b"other complete run\r\n")

        with (
            patch("research_repo_tools.command_timing._acquire", return_value=(b"this run", competing_writer)),
            pytest.raises(FileExistsError),
        ):
            publish_command_timing(self.root, "timing.toml", "result.json")
        assert target.read_bytes() == b"other complete run\r\n"
        assert set(self.root.iterdir()) == before | {target}

    def test_packaged_declarations_and_thin_recipe(self) -> None:
        import tomllib
        from importlib.resources import files

        from research_repo_tools.just_inspect import dry_run, inspect_justfile

        resources = files("research_repo_tools").joinpath("templates")
        for name in ("command-timing.toml", "cargo-examples.toml"):
            assert tomllib.loads(resources.joinpath(name).read_text(encoding="utf-8"))["schema"] == 1
        justfile = self.root / "justfile"
        justfile.write_bytes(resources.joinpath("justfile").read_bytes())
        snapshot = inspect_justfile(self.root)
        assert [item["name"] for item in snapshot.recipes["command-time"]["parameters"]] == ["configuration", "output"]
        command = dry_run(self.root, "command-time", ["timing.toml", "new café.json"])
        assert command.returncode == 0
        assert 'performance command-time "$1" --output "$2"' in command.stderr
        assert not (self.root / "new café.json").exists()

    def test_invalid_policy_fails_before_commands(self, subtests) -> None:
        original = (self.root / "timing.toml").read_text(encoding="utf-8")
        for before, after in (
            ("warmups=1", "warmups=-1"),
            ("warmups=1", "warmups=101"),
            ("repeats=3", "repeats=0"),
            ("repeats=3", "repeats=1001"),
            ("timeout=5", "timeout=nan"),
            ("timeout=5", "timeout=inf"),
            ("timeout=5", "timeout=true"),
            ("schema=1", "schema=true"),
            ('id="z-last"', 'id="a-first"'),
            ('id="z-last"', 'id="bad ID"'),
            ('sources=["work café.py"]', "sources=[]"),
            ('sources=["work café.py"]', 'sources=["missing"]'),
            ('sources=["work café.py"]', 'sources=["../*.py"]'),
            ('sources=["work café.py"]', r'sources=["bad\\*.py"]'),
            ("[environment]", "unknown=true\n[environment]"),
        ):
            with subtests.test(after=after):
                (self.root / "timing.toml").write_text(original.replace(before, after), encoding="utf-8", newline="\n")
                with pytest.raises(ValueError):
                    measure_commands(self.root, "timing.toml")
                assert not (self.root / "events").exists()

    def test_changed_inputs_and_publication_races_reject_without_output(self, subtests) -> None:
        for changed in ("source", "declaration", "executable", "staging", "output"):
            with subtests.test(changed=changed):
                self.declare(warmups=0, repeats=1)
                import research_repo_tools.command_timing as timing
                import research_repo_tools.files as publication_files

                execute = timing.run_command_live
                recorded_file = timing._file
                stage_bytes = publication_files._stage_bytes

                def mutate(*args, **kwargs):
                    result = execute(*args, **kwargs)
                    if changed == "source":
                        self.script.write_bytes(self.script.read_bytes() + b"\n# concurrent edit\n")
                    elif changed == "declaration":
                        path = self.root / "timing.toml"
                        path.write_bytes(path.read_bytes() + b"\n# concurrent edit\n")
                    return result

                def stage(path, payload, **options):
                    candidate = stage_bytes(path, payload, **options)
                    if changed == "staging":
                        self.script.write_bytes(self.script.read_bytes() + b"\n# concurrent staging edit\n")
                    elif changed == "output":
                        (self.root / "result.json").write_bytes(b"another writer")
                    return candidate

                calls = 0

                def file_receipt(path):
                    nonlocal calls
                    receipt = recorded_file(path)
                    if path == Path(sys.executable):
                        calls += 1
                        if calls > 1:
                            receipt = {**receipt, "sha256": "a" * 64}
                    return receipt

                with (
                    patch.object(timing, "run_command_live", side_effect=mutate),
                    patch.object(publication_files, "_stage_bytes", side_effect=stage),
                    patch.object(timing, "_file", side_effect=file_receipt if changed == "executable" else recorded_file),
                ):
                    with pytest.raises(ValueError):
                        publish_command_timing(self.root, "timing.toml", "result.json")
                if changed == "output":
                    assert (self.root / "result.json").read_bytes() == b"another writer"
                    (self.root / "result.json").unlink()
                else:
                    assert not (self.root / "result.json").exists()

    def test_publication_rechecks_which_executable_the_declared_path_selects(self, monkeypatch) -> None:
        import research_repo_tools.files as publication_files

        interpreter = Path(sys.executable)
        earlier = self.root / "earlier"
        earlier.mkdir()
        monkeypatch.setenv("PATH", os.pathsep.join((str(earlier), str(interpreter.parent), os.environ["PATH"])))
        self.declare(warmups=0, repeats=1, preflight_python=interpreter.name)
        stage_bytes = publication_files._stage_bytes

        def shadow_after_staging(path, payload, **options):
            candidate = stage_bytes(path, payload, **options)
            shutil.copy2(interpreter, earlier / interpreter.name)
            return candidate

        with (
            patch.object(publication_files, "_stage_bytes", side_effect=shadow_after_staging),
            pytest.raises(ValueError, match="executable changed.*preflight/0"),
        ):
            publish_command_timing(self.root, "timing.toml", "result.json")
        assert not (self.root / "result.json").exists()
