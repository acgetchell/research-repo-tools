"""Measurement provenance and failure boundaries using small independent fixtures."""

import hashlib
import json
import os
import py_compile
import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixtures import FIXTURES, link_directory, load_script
from tests.fixtures.process_command import COMMAND

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/measure_python_workflows.py"


@pytest.fixture
def harness():
    return load_script(SCRIPT)


def test_failed_child_reports_both_streams_and_case_context(harness):
    with pytest.raises(RuntimeError) as caught:
        harness.execute(
            [sys.executable, COMMAND, "streams", "worker output", "validator problem", "7"],
            env=dict(os.environ),
            label="validation source=fixture interpreter=prepared JIT=off",
        )
    message = str(caught.value)
    assert "exit code 7" in message and "source=fixture" in message
    assert "worker output" in message and "validator problem" in message


def test_timeout_preserves_captured_byte_diagnostic(harness, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 1, output=b"worker progress\r\n", stderr=b"checker blocked\xff")

    monkeypatch.setattr(harness.subprocess, "run", timeout)
    with pytest.raises(
        RuntimeError,
        match="probe timed out after 1 seconds.*",
    ) as caught:
        harness.execute(["prepared-python"], env={}, label="probe", timeout=1)
    assert "checker blocked\ufffd" in str(caught.value)
    assert "worker progress\r\n" in str(caught.value)


def test_python_child_streams_match_utf8_capture_under_legacy_encoding(harness, tmp_path):
    source = tmp_path / "caf\u00e9 source"
    source.mkdir()
    environment = {**os.environ, "PYTHONUTF8": "0", "PYTHONIOENCODING": "cp1252:backslashreplace"}
    before = dict(environment)
    command = [sys.executable, COMMAND, "streams", str(source), str(source), "0"]
    # Capture bytes before decoding: Windows subprocess text readers raise
    # decoding errors in background threads instead of the calling thread.
    legacy = subprocess.run(command, env=environment, check=True, capture_output=True, timeout=30)
    expected = str(source).encode("cp1252", errors="backslashreplace") + os.linesep.encode("ascii")
    assert legacy.stdout == legacy.stderr == expected
    for stream in (legacy.stdout, legacy.stderr):
        with pytest.raises(UnicodeDecodeError):
            stream.decode("utf-8")
    result = harness.execute(
        command,
        env=environment,
        label="historical interpreter transport",
    )
    assert result.stdout == result.stderr == str(source) + "\n"
    assert environment == before


@pytest.mark.parametrize("cleanup_failure", [False, True])
def test_failed_output_write_preserves_evidence_and_cleans_candidate(harness, tmp_path, monkeypatch, caplog, cleanup_failure):
    output = tmp_path / "evidence.json"
    output.write_bytes(b"retained evidence")
    native_fdopen = harness.os.fdopen
    native_unlink = Path.unlink
    partial = OSError("injected partial write")

    class FailedWrite:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def write(self, payload):
            self.stream.write(payload[:3])
            raise partial

    monkeypatch.setattr(harness.os, "fdopen", lambda *args, **kwargs: FailedWrite(native_fdopen(*args, **kwargs)))
    if cleanup_failure:

        def unlink(path, **kwargs):
            if path.parent == tmp_path and path.name.startswith(f".{output.name}."):
                raise OSError("injected candidate cleanup failure")
            return native_unlink(path, **kwargs)

        monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(OSError, match="injected partial write") as caught:
        harness.write_output(output, {"complete": True})
    assert caught.value is partial
    assert output.read_bytes() == b"retained evidence"
    leftovers = set(tmp_path.iterdir()) - {output}
    if cleanup_failure:
        assert len(leftovers) == 1
        candidate = leftovers.pop()
        assert candidate.read_bytes() == b"{\n "
        assert str(candidate) in caplog.text
        assert "injected candidate cleanup failure" in caplog.text
    else:
        assert not leftovers


def test_atomic_output_has_exact_utf8_lf_bytes(harness, tmp_path):
    output = tmp_path / "evidence.json"
    harness.write_output(output, {"complete": True})
    assert output.read_bytes() == b'{\n  "complete": true\n}\n'
    assert list(tmp_path.iterdir()) == [output]


def test_wrong_source_is_rejected_before_workers_and_preserves_output(tmp_path):
    output = tmp_path / "evidence.json"
    output.write_bytes(b"retained evidence")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--source", str(tmp_path), "--files", "1", "--trials", "1", "--output", str(output)],
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 2
    assert "source must contain research_repo_tools/__init__.py" in result.stderr
    assert "Traceback" not in result.stderr
    assert output.read_bytes() == b"retained evidence"


def test_validation_worker_uses_the_tools_reported_by_the_interpreter(harness, tmp_path, monkeypatch, capfd):
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--probe", "interpreter"])
    harness.main()
    probe = json.loads(capfd.readouterr().out)
    assert probe["executable"] == sys.executable
    (tmp_path / "sample.py").touch()
    inventory = tmp_path / "inventory.json"
    inventory.write_bytes(b'["sample.py"]')
    harness.worker("validation", tmp_path, inventory)
    record = harness._probe_record(capfd.readouterr().out, "validation")
    assert record["selected_files"] == 1
    assert record["validator_invocations"] == 3
    assert record["validator_executables"] == sorted(probe["tool_paths"][name] for name in ("ruff", "ty"))


def test_worker_rejects_another_import_origin(harness, tmp_path):
    with pytest.raises(ValueError, match="worker imported a different"):
        harness.check_origin(tmp_path)


@pytest.mark.parametrize("inventory", [[], "", ["a.py", "a.py"], ["a.py", None]])
def test_invalid_inventory_is_rejected_before_measuring(harness, tmp_path, monkeypatch, inventory):
    path = tmp_path / "inventory.json"
    path.write_bytes(json.dumps(inventory).encode("utf-8"))
    monkeypatch.setattr("research_repo_tools.selection.select_files", lambda *a, **kw: pytest.fail("invalid inventory reached selection"))
    with pytest.raises(ValueError, match="benchmark file inventory"):
        harness.worker("selection", tmp_path, path)


def test_incomplete_selection_is_rejected_against_fixture_inventory(harness, tmp_path, monkeypatch):
    from research_repo_tools import selection

    names = ["first.py", "second.py"]
    for name in names:
        (tmp_path / name).write_bytes(b"value = 1\n")
    inventory = tmp_path / "inventory.json"
    inventory.write_text(json.dumps(names), encoding="utf-8", newline="\n")
    monkeypatch.setattr(selection, "select_files", lambda *args, **kwargs: ("first.py",))
    with pytest.raises(ValueError, match="complete benchmark fixture"):
        harness.worker("selection", tmp_path, inventory)


@pytest.fixture
def experiment(harness, tmp_path, monkeypatch):
    source = tmp_path / "src"
    package = source / "research_repo_tools"
    package.mkdir(parents=True)
    origin = package / "__init__.py"
    origin.write_bytes(b"# original source\n")
    tools = {}
    for name in ("ruff", "ty"):
        path = tmp_path / name
        path.write_bytes(f"{name} fixture binary\n".encode("ascii"))
        tools[name] = str(path)
    output = tmp_path / "evidence.json"
    output.write_bytes(b"retained evidence")
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--source", str(source), "--output", str(output), "--files", "1", "--trials", "1"])

    def execute(command, **kwargs):
        if "--version" in command:
            text = f"{Path(command[0]).name} 1.0.0\n"
        elif "--worker" in command:
            text = json.dumps(
                {"seconds": 0.1, "resolve_calls": 1, "validator_invocations": 3, "selected_files": 1, "validator_executables": sorted(tools.values())}
            )
        elif command[1:] == [str(SCRIPT), "--probe", "interpreter"]:
            text = json.dumps({"python": "3.15.0", "tools": {"ruff": "1.0.0", "ty": "1.0.0"}, "tool_paths": tools})
        elif command[1:] == [str(SCRIPT), "--probe", "source"]:
            text = str(origin)
        else:
            text = "command output\n"
        return subprocess.CompletedProcess(command, 0, text, "")

    monkeypatch.setattr(harness, "execute", execute)
    return source, origin, output, execute


def test_source_edit_between_trials_rejects_publication(harness, experiment, monkeypatch):
    _, origin, output, execute = experiment

    def edit(command, **kwargs):
        result = execute(command, **kwargs)
        if "--worker" in command:
            origin.write_bytes(b"# edited while worker ran\n")
        return result

    monkeypatch.setattr(harness, "execute", edit)
    with pytest.raises(ValueError, match="measured source changed"):
        harness.main()
    assert output.read_bytes() == b"retained evidence"


def test_native_version_mismatch_rejects_publication(harness, experiment, monkeypatch):
    _, _, output, execute = experiment

    def drift(command, **kwargs):
        result = execute(command, **kwargs)
        return subprocess.CompletedProcess(command, 0, "ruff 2.0.0\n", "") if "--version" in command else result

    monkeypatch.setattr(harness, "execute", drift)
    with pytest.raises(ValueError, match="native ruff version differs"):
        harness.main()
    assert output.read_bytes() == b"retained evidence"


@pytest.mark.parametrize("field", ["tools", "tool_paths"])
def test_jit_pair_requires_identical_native_tools(harness, experiment, monkeypatch, field):
    _, _, output, execute = experiment
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--jit-pair"])

    def probe(command, **kwargs):
        result = execute(command, **kwargs)
        if command[1:] == [str(SCRIPT), "--probe", "interpreter"]:
            enabled = kwargs["env"]["PYTHON_JIT"] == "1"
            info = json.loads(result.stdout)
            if enabled:
                info[field]["ruff"] += "-different"
            result.stdout = json.dumps({**info, "jit_available": True, "jit_enabled": enabled})
        return result

    monkeypatch.setattr(harness, "execute", probe)
    with pytest.raises(ValueError, match="differ.*JIT"):
        harness.main()
    assert output.read_bytes() == b"retained evidence"


def test_worker_protocol_preserves_unicode_line_separator_inside_a_record(harness):
    path = "check\u2028tools"
    response = json.dumps({"path": path}, ensure_ascii=False)
    assert harness._probe_record(f"diagnostics\r\n{response}\r\n", "worker") == {"path": path}


def test_worker_protocol_rejects_conflicting_measurements(harness):
    with pytest.raises(ValueError, match="invalid JSON"):
        harness._probe_record('{"seconds":150,"seconds":1}', "worker")


def test_source_probe_cannot_silently_use_installed_package(harness, experiment, monkeypatch):
    _, _, output, execute = experiment

    def fallback(command, **kwargs):
        result = execute(command, **kwargs)
        if command[1:] == [str(SCRIPT), "--probe", "source"]:
            return subprocess.CompletedProcess(command, 0, str(SCRIPT), "")
        return result

    monkeypatch.setattr(harness, "execute", fallback)
    with pytest.raises(ValueError, match="imported source differs"):
        harness.main()
    assert output.read_bytes() == b"retained evidence"


def test_complete_experiment_records_bound_source_harness_and_tools(harness, experiment):
    source, origin, output, _ = experiment
    harness.main()
    evidence = json.loads(output.read_bytes())
    module_hash = hashlib.sha256(origin.read_bytes()).hexdigest()
    manifest = f'[["research_repo_tools/__init__.py","{module_hash}"]]'.encode("ascii")
    source_hash = hashlib.sha256(manifest).hexdigest()
    assert evidence["harness_sha256"] == hashlib.sha256(SCRIPT.read_bytes()).hexdigest()
    records = evidence["records"]
    assert sorted(row["mode"] for row in records) == ["help", "selection", "validation", "version"]
    expected_tools = {
        name: {"path": str(output.parent / name), "version_output": f"{name} 1.0.0", "sha256": hashlib.sha256((output.parent / name).read_bytes()).hexdigest()}
        for name in ("ruff", "ty")
    }
    for row in records:
        assert (row["source"], row["source_sha256"]) == (str(source), source_hash)
        assert row["native_tools"] == expected_tools


def test_experiment_imports_measured_source_with_a_stale_bytecode_cache(harness, experiment, monkeypatch):
    source, origin, _, execute = experiment
    # Plant an unchecked cache that fails on import. Only the real source can pass the probe.
    cache = origin.parent / "__pycache__" / f"__init__.{sys.implementation.cache_tag}.pyc"
    py_compile.compile(str(FIXTURES / "must_not_run.py"), cfile=str(cache), invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH, doraise=True)

    def probe(env):
        return subprocess.run([sys.executable, str(SCRIPT), "--probe", "source"], cwd=source.parent, env=env, capture_output=True, encoding="utf-8", timeout=30)

    baseline = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
    stale = probe({**baseline, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(source)})
    assert stale.returncode != 0 and "Unexpected execution" in stale.stderr
    observed = set()

    def observe(command, **kwargs):
        env = kwargs["env"]
        if env.get("PYTHONPATH") == str(source):
            kind = "worker" if "--worker" in command else "cli" if "-m" in command else "probe"
            if kind not in observed:
                fresh = probe(env)
                assert fresh.returncode == 0, fresh.stderr
                assert Path(fresh.stdout.strip()).samefile(origin)
                observed.add(kind)
        return execute(command, **kwargs)

    monkeypatch.setattr(harness, "execute", observe)
    harness.main()
    assert observed == {"probe", "worker", "cli"}


def test_harness_change_rejects_input_verification(harness, tmp_path):
    script = tmp_path / "worker.py"
    script.write_bytes(b"# replaced harness\n")
    with pytest.raises(ValueError, match="measurement harness changed"):
        harness.verify_inputs({}, script, "0" * 64)


@pytest.mark.parametrize("worker_result", ["", "[]", "invalid JSON", '{"seconds":1}'])
def test_unusable_worker_measurements_preserve_prior_evidence(harness, experiment, monkeypatch, worker_result):
    """A process exiting successfully still has to return a valid timed observation."""
    _, _, output, execute = experiment

    def malformed(command, **kwargs):
        if "--worker" in command:
            return subprocess.CompletedProcess(command, 0, worker_result, "")
        return execute(command, **kwargs)

    monkeypatch.setattr(harness, "execute", malformed)
    with pytest.raises(ValueError, match="worker"):
        harness.main()
    assert output.read_bytes() == b"retained evidence"


@pytest.mark.parametrize(
    "seconds,diagnostic",
    [(-1, "worker requires finite nonnegative seconds"), (float("nan"), "worker returned invalid JSON"), (True, "worker requires finite nonnegative seconds")],
    ids=["negative", "nan", "boolean"],
)
def test_worker_duration_must_be_finite_and_nonnegative(harness, experiment, monkeypatch, seconds, diagnostic):
    _, _, output, execute = experiment

    def invalid_duration(command, **kwargs):
        result = execute(command, **kwargs)
        if "--worker" in command:
            record = json.loads(result.stdout)
            record["seconds"] = seconds
            result.stdout = json.dumps(record)
        return result

    monkeypatch.setattr(harness, "execute", invalid_duration)
    with pytest.raises(ValueError, match=diagnostic):
        harness.main()
    assert output.read_bytes() == b"retained evidence"


@pytest.mark.parametrize("target", ["source", "validator"])
def test_measurement_output_cannot_replace_its_inputs(harness, experiment, monkeypatch, target):
    _, origin, output, _ = experiment
    selected = origin if target == "source" else output.parent / "ruff"
    before = selected.read_bytes()
    args = sys.argv.copy()
    args[args.index("--output") + 1] = str(selected)
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(ValueError, match="output overlaps"):
        harness.main()
    assert selected.read_bytes() == before


def test_source_digest_preserves_posix_component_order_across_platforms(harness, tmp_path):
    """Order the logical source paths consistently even when native Path compares case-insensitively."""
    names = ["Z.py", "a/nested.py", "a.py"]
    for name in reversed(names):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"pass\n")
    digest = hashlib.sha256(b"pass\n").hexdigest()
    expected = json.dumps([[name, digest] for name in names], separators=(",", ":")).encode()
    assert harness.source_digest(tmp_path) == hashlib.sha256(expected).hexdigest()


def test_source_digest_hashes_linked_packages_and_diagnoses_cycles(harness, tmp_path):
    root = tmp_path / "links&targets"
    root.mkdir()

    source = root / "src"
    package = root / "shared"
    source.mkdir()
    package.mkdir()
    link_directory(source / "library", package)
    ordinary = root / "ordinary"
    (ordinary / "library").mkdir(parents=True)
    for content in (b"version = 1\n", b"version = 2\n"):
        (package / "__init__.py").write_bytes(content)
        (ordinary / "library/__init__.py").write_bytes(content)
        assert harness.source_digest(source) == harness.source_digest(ordinary)
    link_directory(package / "back", source)
    with pytest.raises(ValueError, match="cycle"):
        harness.source_digest(source)
