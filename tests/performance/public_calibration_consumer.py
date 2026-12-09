"""Exercise Criterion calibration through the installed command in a disposable study."""

import base64
import hashlib
import json
import math
import os
import shutil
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
    answer = Path(mode + ".answer")
    if answer.is_file():
        sys.stdout.buffer.write(answer.read_bytes())
    else:
        print(41 if mode == "incorrect" else 42)
else:
    assert args[0:2] == ["--bench", "--noplot"] and args[-3:-1] == ["--exact", "--"]
    case = args[-1]
    count = int(args[args.index("--sample-size") + 1])
    window = float(args[args.index("--measurement-time") + 1])
    assert float(args[args.index("--warm-up-time") + 1]) > 0 and args[args.index("--nresamples") + 1] == "1000"
    with Path("calls").open("a", encoding="utf-8", newline="\\n") as log:
        print(case, mode, window, file=log)
    if Path("next-input").is_file():
        Path("next-input").replace("workload.dat")
    if Path("interrupt").exists():
        sys.exit(5)
    if not Path("missing-settings").exists():
        # Model a group-level measurement override applied after CLI configuration.
        actual = 10 if Path("fixed-window").exists() else window
        settings = dict(case=case, measurement_ns=round(actual * 1e9), warmup_ns=round(float(args[args.index("--warm-up-time")+1]) * 1e9),
                        sample_size=count, resamples=1000, confidence=float(args[args.index("--confidence-level")+1]))
        Path(os.environ["RRT_CALIBRATION_SETTINGS"]).write_bytes(json.dumps(settings).encode())
    cost = 105 if mode == "slow" else 100
    failures = Path("failed-cases")
    unstable = failures.is_file() and case in failures.read_text(encoding="utf-8").splitlines()
    if unstable:
        cost = 100
    if Path("extreme-ratio").exists():
        cost = 1e200 if mode == "slow" else 1e-200
    out = Path(os.environ["CRITERION_HOME"], "safe-storage", "new")
    out.mkdir(parents=True)
    sample = {"iters": [2] * count, "times": [190] * (count // 2) + [210] * (count - count // 2) if unstable else [2 * cost] * count}
    if Path("samples.json").is_file():
        sample = json.loads(Path("samples.json").read_bytes())[case]
    for name, data in {
        "benchmark": {"full_id": case},
        "sample": sample,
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

    def cli(self, *args, error="", timeout=90):
        result = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-m", "research_repo_tools", "--root", str(self.root), *args],
            capture_output=True,
            timeout=timeout,
            env=self.runtime_env,
        )
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr.decode())
            return {}
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return json.loads(result.stdout)

    def study(self, *args, error="", timeout=90):
        return self.cli("performance", "calibrate", "study.toml", "--checkpoint", "sessions", *args, error=error, timeout=timeout)

    def test_native_control_retains_exact_stdout_when_no_prefix_is_declared(self):
        self.plan.pop("control")
        self.plan["native-control"] = {"args": ["--answer"]}
        self.declare()
        answer = b"\xff42\r\n"
        for arm in ("base", "slow"):
            (self.root / f"{arm}.answer").write_bytes(b" \r\n")
        self.study("--session", "reference-1", error="control did not preserve the result")
        self.assertFalse((self.root / "calls").exists())
        for arm in ("base", "slow"):
            (self.root / f"{arm}.answer").write_bytes(answer)
        self.study("--session", "reference-1", "--resume")
        record = json.loads((self.root / "sessions/unit-reference-1.json").read_bytes())["unit"]
        self.assertEqual({case: base64.b64decode(raw) for case, raw in record["control_outputs"].items()}, {"solver/a": answer, "solver/b": answer})

    def test_native_control_requires_one_result_line_for_the_selected_case(self):
        self.plan.pop("control")
        self.plan["native-control"] = {"args": ["--answer"], "result-prefix": "RESULT {case}: "}
        self.declare()
        for name, answer, options in (
            ("different case", b"RESULT solver/b: 42\n", []),
            ("duplicate", b"RESULT solver/a: 42\nRESULT solver/a: 42\n", ["--resume"]),
        ):
            with self.subTest(name=name):
                for arm in ("base", "slow"):
                    (self.root / f"{arm}.answer").write_bytes(answer)
                self.study("--session", "reference-1", *options, error="expected one native result line for solver/a")
                self.assertFalse((self.root / "calls").exists())
                self.assertEqual(self.study("--report")["completed_sessions"], [])

    def test_result_bytes_must_agree_within_and_between_sessions(self):
        baseline = self.root / "base.answer"
        slowdown = self.root / "slow.answer"
        baseline.write_bytes(b"42\n")
        slowdown.write_bytes(b"42 ")
        calls = self.root / "calls"
        self.study("--session", "reference-1", error="control did not preserve the result for solver/a")
        self.assertFalse(calls.exists())
        self.assertEqual(self.study("--report")["completed_sessions"], [])

        slowdown.write_bytes(b"42\n")
        first = self.study("--resume", "--session", "reference-1")
        measured = calls.read_bytes()
        baseline.write_bytes(b"42 ")
        slowdown.write_bytes(b"42 ")
        self.study("--resume", "--session", "reference-2", error="result controls differ between sessions")
        self.assertEqual(calls.read_bytes(), measured)
        self.assertEqual(self.study("--report"), first)
        baseline.write_bytes(b"42\n")
        slowdown.write_bytes(b"42\n")
        self.assertTrue(self.study("--resume", "--session", "reference-2")["reference_verified"])

    def test_input_changed_during_measurement_can_be_restored_and_retried(self):
        workload = self.root / "workload.dat"
        workload.write_bytes(b"one")
        self.plan["inputs"].append(workload.name)
        self.declare()
        first = self.study("--session", "reference-1")
        retained = self.root / "sessions/unit-reference-1.json"
        original = retained.read_bytes()
        (self.root / "next-input").write_bytes(b"two")
        self.study("--resume", "--session", "reference-2", error="inputs changed during the session")
        self.assertEqual(workload.read_bytes(), b"two")
        self.assertEqual(retained.read_bytes(), original)
        self.assertEqual(self.study("--report"), first)
        workload.write_bytes(b"one")
        self.assertTrue(self.study("--resume", "--session", "reference-2")["reference_verified"])

    def test_reference_must_be_distinguishable_from_trial_and_no_slowdown(self):
        for changes, diagnostic in (
            ({"reference": {"warmup": 4, "measurement": 5.0000000001}}, "require a longer measurement"),
            ({"reference-tolerance": self.plan["target-slowdown"]}, "must leave a strictly positive slowdown"),
        ):
            with self.subTest(changes=changes):
                (self.root / "study.toml").write_bytes(tomli_w.dumps(self.plan | changes).encode())
                self.study("--session", "reference-1", error=diagnostic)
                self.assertFalse((self.root / "sessions").exists())
                self.assertFalse((self.root / "calls").exists())

    def test_trials_resume_and_offline_report(self):
        git_project = os.environ.get("RRT_TEST_CALIBRATION_PROJECT", "")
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

        def reject_record(record, diagnostic):
            record["sha256"] = hashlib.sha256(deterministic_json(record["unit"])).hexdigest()
            path.write_bytes(deterministic_json(record))
            self.study("--report", error=diagnostic)

        for field, key, changed, diagnostic in (
            ("argv", 4, "mixed", "command or order differs"),
            ("effective_settings", "measurement_ns", 999, "effective Criterion settings"),
        ):
            record = json.loads(original)
            record["unit"]["observations"][0][field][key] = changed
            reject_record(record, diagnostic)
        record = json.loads(original)
        record["unit"]["observations"].pop()
        reject_record(record, "incomplete paired session")
        record = json.loads(original)
        record["unit"]["observations"][0]["elapsed_ns"] = 0
        reject_record(record, "invalid calibration wall time")
        record = json.loads(original)
        for proof, diagnostic in ((b"", "missing calibration result control"), (b"43", "result controls differ between sessions")):
            record["unit"]["control_outputs"]["solver/a"] = base64.b64encode(proof).decode("ascii")
            reject_record(record, diagnostic)
        path.write_bytes(original)
        self.plan["seed"] += 1
        self.declare()
        self.study("--report", error="plan or supplier differs from checkpoint")
        self.plan["seed"] -= 1
        self.declare()
        self.assertEqual(self.study("--report"), last)
        path.unlink()
        self.study("--report", error="missing earlier independent calibration session")

    def test_family_qualification_preserves_reference_evidence_and_trial_order(self):
        from research_repo_tools.calibration_plan import Study, parse
        from research_repo_tools.evidence import deterministic_json

        cases = self.plan["cases"]
        cases[1]["family"] = "other"
        cases.append(cases[1] | {"id": "solver/c"})
        self.plan.update({"qualification": "family", "max-false-alarm": 0.7, "min-detection": 0.3})
        self.declare()
        study = parse((self.root / "study.toml").read_bytes())
        assert isinstance(study, Study)
        failures = self.root / "failed-cases"
        failures.write_bytes(b"solver/b\n")
        first = self.study("--session", "reference-1")
        self.assertFalse(any(family["eligible"] for family in first["families"].values()))
        failures.unlink()
        second = self.study("--resume", "--session", "reference-2")
        self.assertFalse(second["reference_verified"])
        self.assertEqual(second["families"]["solve"], dict(reference_verified=True, eligible=True, failures=[]))
        other = second["families"]["other"]
        self.assertFalse(other["eligible"])
        self.assertFalse(other["reference_verified"])
        (failure,) = other["failures"]
        self.assertEqual((failure["case"], failure["session"], failure["failed"]), ("solver/b", "reference-1", ["slowdown", "drift"]))
        self.assertEqual(failure["slowdown"], 0)
        self.assertAlmostEqual(failure["drift"], 210 / 190 - 1)
        journal = self.root / "sessions"
        retained = {path: path.read_bytes() for path in journal.glob("unit-reference-*.json")}
        self.assertEqual(len(retained), 2)
        for session in ("trial-1", "trial-2"):
            result = self.study("--resume", "--session", session)
            trial = json.loads((journal / f"unit-{session}.json").read_bytes())["unit"]
            self.assertEqual(set(trial["control_outputs"]), {"solver/a"})
            expected = [(p.protocol, p.case.id, p.kind, arm) for p in study.schedule(session) if p.case.family == "solve" for arm in p.order]
            self.assertEqual([(o["protocol"], o["case"], o["kind"], o["arm"]) for o in trial["observations"]], expected)
        for row in result["estimates"]:
            good = row["family"] == "solve"
            self.assertEqual(row["decision"], "meets-targets" if good else "inconclusive")
            for kind, rate in row["rates"].items():
                self.assertEqual(rate["sessions"], 2 if good else 0)
                self.assertEqual(rate["count"], 2 if good and kind == "slowdown" else 0)
        self.assertEqual({path: path.read_bytes() for path in retained}, retained)
        (self.root / "harness.py").unlink()
        self.assertEqual(self.study("--report"), result)
        # A newly qualifying reference would require a different trial inventory.
        first_path = journal / "unit-reference-1.json"
        changed = json.loads(retained[first_path])
        passing = json.loads(retained[journal / "unit-reference-2.json"])["unit"]["observations"]
        samples = {row["arm"]: row["sample"] for row in passing if row["case"] == "solver/b"}
        for row in changed["unit"]["observations"]:
            if row["case"] == "solver/b":
                row["sample"] = samples[row["arm"]]
        changed["sha256"] = hashlib.sha256(deterministic_json(changed["unit"])).hexdigest()
        first_path.write_bytes(deterministic_json(changed))
        self.study("--report", error="result controls fields must be")

    def test_all_or_no_families_qualify(self):
        self.plan["cases"][1]["family"] = "other"
        self.plan["qualification"] = "family"
        self.declare()
        for checkpoint, eligible in (("all", True), ("none", False)):
            with self.subTest(checkpoint=checkpoint):
                if not eligible:
                    (self.root / "failed-cases").write_bytes(b"solver/a\nsolver/b\n")
                args = ("performance", "calibrate", "study.toml", "--checkpoint", checkpoint)
                self.cli(*args, "--session", "reference-1")
                report = self.cli(*args, "--resume", "--session", "reference-2")
                self.assertEqual(report["reference_verified"], eligible)
                self.assertEqual([row["eligible"] for row in report["families"].values()], [eligible, eligible])
                if eligible:
                    report = self.cli(*args, "--resume", "--session", "trial-1")
                else:
                    self.cli(*args, "--resume", "--session", "trial-1", error="did not verify")
                for estimate in report["estimates"]:
                    self.assertEqual([r["sessions"] for r in estimate["rates"].values()], [int(eligible)] * 2)
                self.assertEqual(self.cli(*args, "--report"), report)

    def test_native_criterion_adapter(self):
        source = Path(__file__).resolve().parents[1] / "fixtures" / "criterion-calibration"
        crate = self.root / "native"
        shutil.copytree(source, crate)
        output = self.root / "ordinary results"
        env = {k: v for k, v in self.runtime_env.items() if k not in {"RRT_CALIBRATION_SETTINGS", "CARGO_CRITERION_PORT"}}
        env["CRITERION_HOME"] = str(output)

        def run(*args, timeout=30):
            p = subprocess.run(args, cwd=self.root, env=env, capture_output=True, timeout=timeout)
            self.assertEqual(p.returncode, 0, p.stderr.decode(errors="replace"))
            return p.stdout

        run(sys.executable, "-I", "-m", "research_repo_tools", "templates", "criterion-calibration.rs", "--output", "native/benches/support/calibration.rs")
        # Keep the exported implementation within the concrete-error contract enforced by benchmark consumers.
        self.assertNotRegex(
            (crate / "benches/support/calibration.rs").read_text(encoding="utf-8"),
            r"Box\s*<\s*dyn\s+(?:std::error::)?Error|&\s*dyn\s+(?:std::error::)?Error|anyhow::Error",
        )
        target = self.root / "build"
        build = ("--bench", "control", "--locked", "--manifest-path", str(crate / "Cargo.toml"), "--target-dir", str(target))
        run("cargo", "clippy", *build, "--", "-Dwarnings", timeout=240)
        artifacts = run("cargo", "build", *build, "--message-format=json", timeout=240)
        (binary,) = (
            Path(record["executable"])
            for line in artifacts.splitlines()
            if (record := json.loads(line)).get("executable") and record["target"]["kind"] == ["bench"] and record["target"]["name"] == "control"
        )
        self.assertEqual(set(run(binary, "--list").strip().splitlines()), {b"solver/a: benchmark", b"solver/another: benchmark"})
        self.assertIn(b"Testing solver/another", run(binary, "--test"))
        malformed = subprocess.run(
            [binary, "--bench", "--noplot", "--exact", "--", "solver/a"],
            env={**env, "RRT_CALIBRATION_SETTINGS": str(self.root / "invalid.json")},
            capture_output=True,
            timeout=30,
        )
        self.assertNotEqual(malformed.returncode, 0)
        self.assertIn(b"missing calibration option --warm-up-time", malformed.stderr)
        self.assertFalse((self.root / "invalid.json").exists())
        run(binary, "--bench", "--noplot", "--exact", "--", "solver/a")
        ordinary = output / "solver" / "a" / "new"
        self.assertEqual(len(json.loads((ordinary / "sample.json").read_bytes())["iters"]), 12)
        self.assertEqual(json.loads((ordinary / "estimates.json").read_bytes())["median"]["confidence_interval"]["confidence_level"], 0.9)

        self.plan.update(
            {
                "cases": [{"id": "solver/a", "family": "solve", "baseline": [str(binary)], "slowdown": [str(binary)]}],
                "protocols": {"current": {"warmup": 0.005, "measurement": 0.01}, "short": {"warmup": 0.004, "measurement": 0.008}},
                "reference": {"warmup": 0.007, "measurement": 0.02},
                "resamples": 1500,
                "confidence": 0.93,
            }
        )
        self.declare()
        report = self.study("--session", "reference-1")
        self.assertEqual(self.study("--report"), report)
        unit = json.loads((self.root / "sessions" / "unit-reference-1.json").read_bytes())["unit"]
        self.assertEqual(len(unit["observations"]), 2)
        for arm in unit["observations"]:
            self.assertEqual(
                arm["effective_settings"], dict(case="solver/a", warmup_ns=7000000, measurement_ns=20000000, sample_size=10, resamples=1500, confidence=0.93)
            )
            (case,) = arm["sample"]["cases"]
            self.assertEqual(json.loads(base64.b64decode(case["benchmark"]))["full_id"], "solver/a")
            self.assertEqual(len(json.loads(base64.b64decode(case["sample"]))["iters"]), 10)
            self.assertEqual(json.loads(base64.b64decode(case["estimates"]))["median"]["confidence_interval"]["confidence_level"], 0.93)

    def test_cargo_targets_become_runnable_only_after_both_arms_are_bound(self):
        from research_repo_tools.calibration_plan import CargoStudy, parse

        self.plan["cargo"] = {"targets": {"case": {"package": "fixture", "bench": "control"}}, "baseline": {}, "slowdown": {}}
        self.plan["cases"] = [{"id": "solver/a", "family": "solver", "target": "case"}]
        parsed = parse(tomli_w.dumps(self.plan).encode())
        assert isinstance(parsed, CargoStudy)
        with self.assertRaises(ValueError):
            parsed.bind_artifacts({"baseline": {"case": "built/base"}, "slowdown": {}})
        study = parsed.bind_artifacts({"baseline": {"case": "built/base"}, "slowdown": {"case": "built/slow"}})
        (pair,) = study.schedule("reference-1")
        self.assertEqual(study.argv(pair, "baseline")[0], "built/base")
        self.assertEqual(study.argv(pair, "comparison")[0], "built/slow")

    def test_cargo_build_that_changes_an_input_discards_its_artifacts(self):
        (self.root / "Cargo.toml").write_bytes(b'[package]\nname="fixture"\nversion="0.1.0"\nedition="2024"\n[[bench]]\nname="control"\nharness=false\n')
        (self.root / "Cargo.lock").write_bytes(b'version = 4\n[[package]]\nname = "fixture"\nversion = "0.1.0"\n')
        (self.root / "benches").mkdir()
        (self.root / "benches/control.rs").write_bytes(b"fn main() {}\n")
        (self.root / "build.rs").write_bytes(b'fn main() { std::fs::write("workload.dat", b"changed").unwrap(); }\n')
        workload = self.root / "workload.dat"
        workload.write_bytes(b"original")
        self.plan["cargo"] = {"targets": {"case": {"package": "fixture", "bench": "control"}}, "profile": "dev", "baseline": {}, "slowdown": {}}
        self.plan["cases"] = [{"id": "solver/a", "family": "solver", "target": "case"}]
        self.plan["inputs"] = ["workload.dat"]
        self.declare()
        self.study("--series", error="calibration inputs changed during the Cargo build")
        self.assertEqual(workload.read_bytes(), b"changed")
        self.assertFalse((self.root / "sessions").exists())
        self.assertEqual(list(self.root.glob("sessions.cargo-*")), [])

    def test_cargo_series_with_two_native_oracles(self):
        from research_repo_tools.changelog import template

        source = Path(__file__).resolve().parents[1] / "fixtures" / "criterion-calibration"
        shutil.copytree(source, self.root, dirs_exist_ok=True)
        adapter = "benches/support/calibration.rs"
        (self.root / adapter).parent.mkdir(exist_ok=True)
        (self.root / adapter).write_bytes(template("criterion-calibration.rs").encode())
        self.plan.pop("control")
        self.plan.update(
            {
                "cargo": {
                    "profile": "dev",
                    "targets": {
                        "product": {"bench": "control", "package": "calibration-fixture"},
                        "square": {"bench": "square", "package": "calibration-fixture", "features": ["square"]},
                    },
                    "baseline": {"env": {"FIXTURE_ARM": "base"}},
                    "slowdown": {"env": {"FIXTURE_ARM": "slow"}},
                },
                "native-control": {"args": ["--answer"], "env": {"FIXTURE_ORACLE": "1"}, "result-prefix": "RESULT {case} "},
                "cases": [
                    {"id": "solver/a", "family": "solver", "target": "product"},
                    {"id": "square/seven", "family": "square", "target": "square"},
                ],
                "inputs": [adapter, "benches/control.rs", "benches/square.rs"],
                "toolchain": ["rustc", "--version", "--verbose"],
                "protocols": {"current": {"warmup": 0.005, "measurement": 0.01}, "short": {"warmup": 0.004, "measurement": 0.008}},
                "reference": {"warmup": 0.007, "measurement": 0.02},
                "target-slowdown": 1e8,
            }
        )
        self.declare()
        mismatch = self.root / "mismatch"
        mismatch.touch()
        self.study("--series", error="control did not preserve the result for square/seven", timeout=480)
        self.assertEqual(self.study("--report")["completed_sessions"], [])
        mismatch.unlink()
        initial = self.study("--resume", "--session", "reference-1")
        identity = initial["identity"]
        paths = [self.root / path for arm in identity["cargo_artifacts"].values() for path in arm.values()]
        self.assertEqual(len(set(paths)), 4)
        for path in paths:
            executable = identity["executables"][path.relative_to(self.root).as_posix()]
            self.assertEqual(executable["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        unit = self.root / "sessions/unit-reference-1.json"
        retained = unit.read_bytes()
        proofs = json.loads(retained)["unit"]["control_outputs"]
        self.assertEqual({k: base64.b64decode(v) for k, v in proofs.items()}, {"solver/a": b"42", "square/seven": b"49"})
        binary = paths[0]
        original = binary.rename(binary.with_suffix(".original"))
        shutil.copy2(original, binary)
        with binary.open("ab") as stream:
            stream.write(b"changed")
        self.study("--resume", "--series", error="checkpoint identity changed (executables)")
        original.replace(binary)
        mismatch.touch()
        self.study("--resume", "--series", error="control did not preserve the result for square/seven")
        mismatch.unlink()
        final = self.study("--resume", "--series")
        self.assertEqual(unit.read_bytes(), retained)
        self.assertEqual(final["completed_sessions"], ["reference-1", "reference-2"])
        self.assertFalse(any(row["eligible"] for row in final["families"].values()))
        self.assertFalse(list(unit.parent.glob("unit-trial*")))
        for path in paths:
            path.unlink()
        self.assertEqual(self.study("--report"), final)

    def test_series_checks_host_before_each_new_session(self):
        probe = [sys.executable, "-c", "from pathlib import Path; print(Path('ready').read_bytes())"]
        self.plan["series"] = {"readiness": [{"command": probe, "matches": "quiet"}], "consecutive": 2, "interval": 0.01, "timeout": 5}
        self.plan["qualification"] = "family"
        self.plan["cases"][1]["family"] = "unqualified"
        (self.root / "failed-cases").write_bytes(b"solver/b\n")
        self.declare()
        ready = self.root / "ready"
        self.study("--series", error="exit status")
        self.assertFalse((self.root / "calls").exists())
        ready.write_bytes(b"quiet")
        report = self.study("--series", "--resume")
        self.assertEqual(report["completed_sessions"], ["reference-1", "reference-2", "trial-1", "trial-2"])
        for name in report["completed_sessions"]:
            record = json.loads((self.root / f"sessions/unit-{name}.json").read_bytes())["unit"]
            self.assertEqual([[output.strip() for output in reading] for reading in record["host_readiness"]], [["b'quiet'"]] * 2)
            self.assertEqual(set(record["control_outputs"]), {"solver/a"} if name.startswith("trial-") else {"solver/a", "solver/b"})
        ready.unlink()
        self.assertEqual(self.study("--series", "--resume"), report)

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
        from research_repo_tools.calibration_plan import Study, parse

        self.plan.update({"max-false-alarm": 0.7, "min-detection": 0.3})
        study = parse(tomli_w.dumps(self.plan).encode())
        assert isinstance(study, Study)
        rows = [
            Result(session, pair.protocol, pair.case.family, pair.case.id, pair.kind, 1.05 if pair.kind == "slowdown" else 1.0, 0.0, 3)
            for session in study.settings.sessions
            for pair in study.schedule(session)
        ]

        def score(observations):
            estimates = report(study, observations, list(study.settings.sessions))["estimates"]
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
        edge = replace(study, settings=replace(study.settings, target=0.25, tolerance=0.24999999999999997))
        references = [row for row in rows if row.protocol == "reference"]
        for ratio, accepted in ((104 / 100, True), (106 / 100, True), (math.nextafter(1.04, 0), False), (math.nextafter(1.06, math.inf), False)):
            with self.subTest(ratio=ratio):
                self.assertEqual(references_verified(study, [replace(row, ratio=ratio) for row in references]), accepted)
        self.assertFalse(references_verified(edge, [replace(row, ratio=1.0) for row in references]))
        self.assertTrue(references_verified(edge, [replace(row, ratio=1.25) for row in references]))
        tiny_threshold = report(replace(study, settings=replace(study.settings, threshold=1e-20)), rows, list(study.settings.sessions))["estimates"]
        assert isinstance(tiny_threshold, list)
        for estimate in tiny_threshold:
            self.assertEqual(estimate["rates"]["control"]["count"], 0)

    def test_drift_uses_relative_change_between_medians_of_raw_halves(self):
        self.plan["sample-size"] = 12
        self.plan["max-drift"] = 0.05
        self.plan["inputs"].append("samples.json")
        self.plan["cases"].append(self.plan["cases"][0] | {"id": "solver/c"})
        samples = {
            "solver/a": [100] * 6 + [105] * 6,
            "solver/b": [100] * 6 + [95] * 6,
            "solver/c": [1e308, 1.2e308] * 3 + [1.2e308, 1e308] * 3,
        }
        (self.root / "samples.json").write_bytes(json.dumps({case: {"iters": [1] * 12, "times": times} for case, times in samples.items()}).encode())
        self.declare()
        first = self.study("--session", "reference-1")
        self.assertEqual({row["case"]: row["drift"] for row in first["pairs"]}, {"solver/a": 0.05, "solver/b": 0.05, "solver/c": 0.0})
        self.assertTrue(self.study("--resume", "--session", "reference-2")["reference_verified"])

    def test_result_and_reference_controls(self):
        self.plan["cases"][1]["family"] = "other"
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
        self.assertEqual(result["qualification"], "study")
        self.assertTrue(result["families"]["other"]["reference_verified"])
        self.assertFalse(result["families"]["other"]["eligible"])
        self.cli(*args, "--resume", "--session", "trial-1", error="did not verify")
        self.assertEqual((self.root / "calls").read_text(encoding="utf-8").count("\n"), 8)


if __name__ == "__main__":
    unittest.main()
