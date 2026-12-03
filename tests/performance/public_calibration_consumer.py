"""Exercise Criterion calibration through the installed command in a disposable study."""

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any, override

import tomli_w

HARNESS = """
import json, os, sys
from pathlib import Path
mode, *args = sys.argv[1:]
if mode == "check":
    case, command = args
    # Result oracle outside the timing loop, using the selected workload.
    import subprocess
    result = subprocess.check_output([*json.loads(command), "--answer", case])
    assert result.strip() == b"42"
    sys.stdout.buffer.write(result)
elif "--answer" in args:
    print(41 if mode == "incorrect" else 42)
else:
    assert args[0:2] == ["--bench", "--noplot"] and args[-3:-1] == ["--exact", "--"]
    case = args[-1]
    count = int(args[args.index("--sample-size") + 1])
    window = float(args[args.index("--measurement-time") + 1])
    assert float(args[args.index("--warm-up-time") + 1]) > 0 and args[args.index("--nresamples") + 1] == "1000"
    with Path("calls").open("a", encoding="utf-8", newline="\\n") as log:
        print(case, mode, window, file=log)
    if Path("interrupt").exists():
        sys.exit(5)
    if not Path("missing-settings").exists():
        # Model a group-level measurement override applied after CLI configuration.
        actual = 10 if Path("fixed-window").exists() else window
        settings = dict(case=case, measurement_ns=round(actual * 1e9), warmup_ns=round(float(args[args.index("--warm-up-time")+1]) * 1e9),
                        sample_size=count, resamples=1000, confidence=float(args[args.index("--confidence-level")+1]))
        Path(os.environ["RRT_CALIBRATION_SETTINGS"]).write_bytes(json.dumps(settings).encode())
    cost = 105 if mode == "slow" else 100
    if Path("extreme-ratio").exists():
        cost = 1e200 if mode == "slow" else 1e-200
    out = Path(os.environ["CRITERION_HOME"], "safe-storage", "new")
    out.mkdir(parents=True)
    for name, data in {
        "benchmark": {"full_id": case},
        "sample": {"iters": [2] * count, "times": [2 * cost] * count},
        "estimates": {"median": {"point_estimate": cost, "confidence_interval": {
            "confidence_level": float(args[args.index("--confidence-level") + 1]), "lower_bound": cost, "upper_bound": cost}}},
    }.items():
        (out / (name + ".json")).write_bytes(json.dumps(data).encode())
"""


class TestCalibration(unittest.TestCase):
    @override
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix="criterion study café "))
        self.root = Path(temporary).resolve()
        self.runtime_env = os.environ.copy()
        (self.root / "pyproject.toml").write_bytes(b'[project]\nname="fixture"\nversion="1"\n')
        (self.root / "harness.py").write_bytes(HARNESS.encode())
        command = [sys.executable, "-I", "harness.py"]
        self.plan: dict[str, Any] = {
            "schema": 1,
            "seed": 52,
            "reference-sessions": 2,
            "trial-sessions": 2,
            "sample-size": 10,
            "resamples": 1000,
            "confidence": 0.95,
            "target-slowdown": 0.05,
            "reference-tolerance": 0.01,
            "decision-threshold": 0.03,
            "max-drift": 0.02,
            "max-false-alarm": 0.05,
            "min-detection": 0.9,
            "timeout": 15,
            "inputs": ["harness.py"],
            "toolchain": [sys.executable, "--version"],
            "control": [*command, "check"],
            "protocols": {"current": {"warmup": 3, "measurement": 5}, "short": {"warmup": 1, "measurement": 3}},
            "reference": {"warmup": 4, "measurement": 8},
            "cases": [{"id": name, "family": "solve", "baseline": [*command, "base"], "slowdown": [*command, "slow"]} for name in ("solver/a", "solver/b")],
        }
        self.declare()

    def declare(self):
        (self.root / "study.toml").write_bytes(tomli_w.dumps(self.plan).encode())

    def cli(self, *args, error=""):
        result = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-m", "research_repo_tools", "--root", str(self.root), *args],
            capture_output=True,
            timeout=90,
            env=self.runtime_env,
        )
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr.decode())
            return {}
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return json.loads(result.stdout)

    def study(self, *args, error=""):
        return self.cli("performance", "calibrate", "study.toml", "--checkpoint", "sessions", *args, error=error)

    def test_trials_resume_and_offline_report(self):
        git_project = os.environ.get("RRT_TEST_CALIBRATION_PROJECT")
        if git_project:
            # Use the real, installed tooling environment with private declarations
            # and evidence. No test writes to the original Git-pinned consumer.
            for name in ("pyproject.toml", "uv.lock"):
                (self.root / name).write_bytes((Path(git_project) / name).read_bytes())
            self.runtime_env["UV_PROJECT_ENVIRONMENT"] = str(Path(git_project) / ".venv")
        first = self.study("--session", "reference-1")
        self.assertFalse(first["reference_verified"])
        self.assertEqual(first["completed_sessions"], ["reference-1"])
        if git_project:
            self.assertEqual(first["identity"]["supplier"]["revision"], os.environ["RRT_TEST_CALIBRATION_COMMIT"])
            self.cli("performance", "release", "absent.toml", "--release-intent", error="published registry dependency")
            self.cli("release", "dependencies", error="published registry dependency")
        self.study("--resume", "--session", "trial-1", error="next independent session is reference-2")
        (self.root / "interrupt").touch()
        self.study("--resume", "--session", "reference-2", error="exit status 5")
        (self.root / "interrupt").unlink()
        self.assertEqual(self.study("--report"), first)
        self.assertTrue(self.study("--resume", "--session", "reference-2")["reference_verified"])
        for session in ("trial-1", "trial-2"):
            last = self.study("--resume", "--session", session)
        self.assertCountEqual([(row["protocol"], row["family"]) for row in last["estimates"]], [("current", "solve"), ("short", "solve")])
        for row in last["estimates"]:
            control, slowdown = row["rates"]["control"], row["rates"]["slowdown"]
            self.assertEqual((control["count"], slowdown["count"], control["sessions"], slowdown["sessions"]), (0, 2, 2, 2))
            self.assertAlmostEqual(control["upper"], 0.6576197725)
            self.assertAlmostEqual(slowdown["lower"], 0.3423802275)
            self.assertEqual(row["decision"], "inconclusive")
            self.assertGreater(control["wall_ns"], 0)
        before = (self.root / "calls").read_bytes()
        self.assertEqual(self.study("--resume", "--session", "trial-2"), last)
        (self.root / "harness.py").unlink()
        self.assertEqual(self.study("--report"), last)
        self.assertEqual((self.root / "calls").read_bytes(), before)
        self.assertEqual(len(before.splitlines()), 2 * 2 * 2 + 1 + 2 * 2 * 2 * 2 * 2)
        path = self.root / "sessions/unit-trial-1.json"
        from research_repo_tools.evidence import deterministic_json

        original = path.read_bytes()
        for field, key, changed, diagnostic in (
            ("argv", 4, "mixed", "command or order differs"),
            ("effective_settings", "measurement_ns", 999, "effective Criterion settings"),
        ):
            record = json.loads(original)
            record["unit"]["observations"][0][field][key] = changed
            record["sha256"] = hashlib.sha256(deterministic_json(record["unit"])).hexdigest()
            path.write_bytes(deterministic_json(record))
            self.study("--report", error=diagnostic)
        path.unlink()
        self.study("--report", error="missing earlier independent calibration session")

    def test_effective_settings_and_representable_plan_are_required(self):
        self.plan["min-detection"] = 0
        self.declare()
        self.study("--session", "reference-1", error="min-detection must be a finite positive number")
        self.plan.update({"min-detection": 0.9, "max-false-alarm": 0})
        self.plan["confidence"] = 1e-20
        self.declare()
        self.study("--session", "reference-1", error="invalid calibration confidence")
        self.plan["confidence"] = 0.95
        for seconds in (1e-20, 1e25):
            self.plan["protocols"]["short"]["warmup"] = seconds
            self.declare()
            self.study("--session", "reference-1", error="representable Rust Duration")
        self.assertFalse((self.root / "sessions").exists())
        self.plan["protocols"]["short"]["warmup"] = 1
        self.declare()
        (self.root / "extreme-ratio").touch()
        self.study("--session", "reference-1", error="calibration median ratio must be a finite positive number")
        self.assertEqual(self.study("--report")["completed_sessions"], [])
        (self.root / "extreme-ratio").unlink()
        (self.root / "missing-settings").touch()
        self.study("--resume", "--session", "reference-1", error="did not record effective Criterion settings")
        (self.root / "missing-settings").unlink()
        (self.root / "fixed-window").touch()
        self.study("--resume", "--session", "reference-1", error="effective Criterion settings for")
        self.assertEqual(self.study("--report")["completed_sessions"], [])
        (self.root / "fixed-window").unlink()
        self.assertEqual(self.study("--resume", "--session", "reference-1")["completed_sessions"], ["reference-1"])

    def test_control_exit_and_timeout_release_descendant_workloads(self):
        (self.root / "worker.py").write_bytes(b"""import sqlite3, time
from pathlib import Path
from contextlib import closing
with closing(sqlite3.connect("workload.db")) as owner:
    owner.execute("BEGIN EXCLUSIVE")
    Path("ready").touch()
    while not Path("stop").exists():
        time.sleep(0.02)
""")
        (self.root / "control.py").write_bytes(b"""import os, signal, subprocess, sys, time
from pathlib import Path
worker = subprocess.Popen([sys.executable, "-I", "worker.py"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
while not Path("ready").is_file():
    time.sleep(0.01)
if Path("exit-early").exists():
    os._exit(5)
if Path("interrupt-launcher").exists():
    assert os.getppid() == os.getpgrp()
    os.kill(os.getppid(), signal.SIGKILL)
worker.wait()
""")
        self.plan.update({"control": [sys.executable, "-I", "control.py"], "timeout": 2})
        self.declare()
        modes = [("timeout", "timed out"), ("exit-early", "exit status 5")]
        if os.name == "posix":
            modes.append(("interrupt-launcher", "exit status -9"))
        try:
            for mode, diagnostic in modes:
                (self.root / mode).touch()
                self.cli("performance", "calibrate", "study.toml", "--checkpoint", "journal-" + mode, "--session", "reference-1", error=diagnostic)
                self.assertTrue((self.root / "ready").is_file(), f"{mode} workload must have acquired the database lock")
                with closing(sqlite3.connect(self.root / "workload.db", timeout=0)) as probe:
                    probe.execute("BEGIN EXCLUSIVE")
                self.assertFalse((self.root / ("journal-" + mode) / "unit-reference-1.json").exists())
                (self.root / "ready").unlink()
                (self.root / mode).unlink()
        finally:
            (self.root / "stop").touch()

    def test_standalone_consumer_and_undeclared_git_lock(self):
        (self.root / "pyproject.toml").unlink()
        self.study("--session", "reference-1")
        (self.root / "uv.lock").write_bytes(b'[[package]]\nname="research-repo-tools"\nsource={git="https://github.com/example/tool"}\n')
        self.study("--report", error="exact declared, locked and installed Git supplier")

    def test_posix_cleanup_accepts_an_exited_worker_before_its_parent_reaps_it(self):
        if sys.platform == "win32":
            self.skipTest("POSIX process group lifecycle")
        from research_repo_tools._calibration_process import _wait_for_posix_group

        with subprocess.Popen([sys.executable, "-I", "-S", "-c", "pass"], start_new_session=True) as worker:
            exited = os.waitid(os.P_PID, worker.pid, os.WEXITED | os.WNOWAIT)
            assert exited is not None
            self.assertEqual(exited.si_pid, worker.pid)
            _wait_for_posix_group(worker.pid)

    def test_linux_zombie_leader_with_live_threads_keeps_group_active(self):
        from research_repo_tools._calibration_process import _only_exited_members

        other = b"123 R 3\n"
        exited = b"456 Zs 1\n"
        self.assertTrue(_only_exited_members(other + exited, 456, linux=True))
        self.assertFalse(_only_exited_members(other, 456, linux=True))
        self.assertFalse(_only_exited_members(exited + b"456 Zl 2\n", 456, linux=True))
        self.assertFalse(_only_exited_members(exited + b"456 S 1\n", 456, linux=True))

    def test_family_decision_counts_sessions_and_requires_stability(self):
        from dataclasses import replace

        from research_repo_tools.calibration_analysis import Result, references_verified, report
        from research_repo_tools.calibration_plan import parse

        self.plan.update({"max-false-alarm": 0.7, "min-detection": 0.3})
        study = parse(tomli_w.dumps(self.plan).encode())
        rows = [
            Result(session, pair.protocol, pair.case.family, pair.case.id, pair.kind, 1.05 if pair.kind == "slowdown" else 1.0, 0.0, 3)
            for session in study.sessions
            for pair in study.schedule(session)
        ]

        def score(observations):
            estimates = report(study, observations, list(study.sessions))["estimates"]
            assert isinstance(estimates, list)
            self.assertCountEqual([(row["protocol"], row["family"]) for row in estimates], [("current", "solve"), ("short", "solve")])
            return estimates

        for row in score(rows):
            self.assertEqual(row["decision"], "meets-targets")
        mixed = [replace(row, ratio=1.05 if row.kind == "control" else 1.0) if row.case == "solver/a" and row.session == "trial-2" else row for row in rows]
        for result in score(mixed):
            self.assertEqual(result["decision"], "inconclusive")
            self.assertEqual([(rate["count"], rate["sessions"]) for rate in result["rates"].values()], [(1, 2), (1, 2)])
        for row in score([replace(row, drift=0.04) if row.session == "trial-1" else row for row in rows]):
            self.assertEqual(row["decision"], "inconclusive")
        edge = replace(study, target=0.25, tolerance=0.24999999999999997)
        references = [row for row in rows if row.protocol == "reference"]
        self.assertFalse(references_verified(edge, [replace(row, ratio=1.0) for row in references]))
        self.assertTrue(references_verified(edge, [replace(row, ratio=1.25) for row in references]))
        tiny_threshold = report(replace(study, threshold=1e-20), rows, list(study.sessions))["estimates"]
        assert isinstance(tiny_threshold, list)
        for estimate in tiny_threshold:
            self.assertEqual(estimate["rates"]["control"]["count"], 0)

    def test_result_and_reference_controls(self):
        slow = self.plan["cases"][0]["slowdown"]
        slow[-1] = "incorrect"
        self.declare()
        self.study("--session", "reference-1", error="exit status")
        self.assertFalse((self.root / "calls").exists())
        slow[-1] = "base"
        self.declare()
        self.study("--resume", "--session", "reference-1", error="checkpoint identity changed")
        args = ["performance", "calibrate", "study.toml", "--checkpoint", "invalid"]
        self.cli(*args, "--session", "reference-1")
        result = self.cli(*args, "--resume", "--session", "reference-2")
        self.assertFalse(result["reference_verified"])
        self.cli(*args, "--resume", "--session", "trial-1", error="did not verify")
        self.assertEqual((self.root / "calls").read_text(encoding="utf-8").count("\n"), 8)


if __name__ == "__main__":
    unittest.main()
