"""Exercise Criterion calibration through the installed command in a disposable study."""

import base64
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from contextlib import closing
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import tomli_w

from research_repo_tools import measurement
from research_repo_tools.complete_runs import CompletePolicy, UniformCount
from research_repo_tools.criterion import ConfidenceInterval, Estimate, Sample
from research_repo_tools.criterion_baselines import validate_saved_sample
from research_repo_tools.criterion_inventory import DiscoveryCommand, DiscoveryPlan, discover_inventory
from tests.doubles import temporary_mapping
from tests.fixtures import FIXTURES


class TestCalibration:
    @pytest.fixture(autouse=True)
    def prepare_calibration(self, resources):
        self.root = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="criterion study café "))).resolve()
        for arm in ("base", "slow"):
            (self.root / f"{arm}.answer").write_bytes(b"42\n")
        self.runtime_env = os.environ.copy()
        (self.root / "pyproject.toml").write_bytes(b'[project]\nname="fixture"\nversion="1"\n')
        shutil.copyfile(FIXTURES / "performance_calibration.py", self.root / "harness.py")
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
            "native-control": {"args": ["--answer"]},
            "protocols": {"current": {"warmup": 3, "measurement": 5}, "short": {"warmup": 1, "measurement": 3}},
            "reference": {"warmup": 4, "measurement": 8},
            "cases": [{"id": name, "family": "solve", "baseline": [*command, "base"], "slowdown": [*command, "slow"]} for name in ("solver/a", "solver/b")],
        }
        self.write_samples()
        self.declaration = None

    @pytest.fixture
    def custom_control(self):
        """Only the external oracle needs to launch and check the selected workload itself."""
        del self.plan["native-control"]
        self.plan["control"] = [sys.executable, "-I", "harness.py", "check"]

    def write_samples(self, overrides=None, *, base=100, slow=105):
        """Prepare the exact observations for each arm before launching the CLI."""
        count = self.plan["sample-size"]
        arms = {arm: {"iters": [2] * count, "times": [2 * cost] * count, "median": cost} for arm, cost in (("base", base), ("slow", slow))}
        samples = {case["id"]: arms for case in self.plan["cases"]}
        (self.root / "samples.json").write_bytes(json.dumps(samples | (overrides or {})).encode())

    def cli(self, *args, error="", timeout=90):
        result = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-m", "research_repo_tools", "--root", str(self.root), *args],
            capture_output=True,
            timeout=timeout,
            env=self.runtime_env,
        )
        if error:
            assert result.returncode != 0
            assert error in result.stderr.decode()
            return {}
        assert result.returncode == 0, result.stderr.decode()
        return json.loads(result.stdout)

    def study(self, *args, checkpoint="sessions", error="", timeout=90):
        # Leave the original file untouched on retries and offline reads.
        declaration = tomli_w.dumps(self.plan).encode()
        if declaration != self.declaration:
            (self.root / "study.toml").write_bytes(declaration)
            self.declaration = declaration
        return self.cli("performance", "calibrate", "study.toml", "--checkpoint", checkpoint, *args, error=error, timeout=timeout)

    def test_native_control_retains_exact_stdout_when_no_prefix_is_declared(self):
        answer = b"\xff42\r\n"
        for arm in ("base", "slow"):
            (self.root / f"{arm}.answer").write_bytes(b" \r\n")
        self.study("--session", "reference-1", error="control did not preserve the result")
        assert not (self.root / "calls").exists()
        for arm in ("base", "slow"):
            (self.root / f"{arm}.answer").write_bytes(answer)
        self.study("--session", "reference-1", "--resume")
        record = json.loads((self.root / "sessions/unit-reference-1.json").read_bytes())["unit"]
        assert {case: base64.b64decode(raw) for case, raw in record["control_outputs"].items()} == {"solver/a": answer, "solver/b": answer}

    def test_native_control_requires_one_result_line_for_the_selected_case(self, subtests):
        self.plan["native-control"]["result-prefix"] = "RESULT {case}: "
        for name, answer, options in (
            ("different case", b"RESULT solver/b: 42\n", []),
            ("duplicate", b"RESULT solver/a: 42\nRESULT solver/a: 42\n", ["--resume"]),
        ):
            with subtests.test(name=name):
                for arm in ("base", "slow"):
                    (self.root / f"{arm}.answer").write_bytes(answer)
                self.study("--session", "reference-1", *options, error="expected one native result line for solver/a")
                assert not (self.root / "calls").exists()
                assert self.study("--report")["completed_sessions"] == []

    def test_result_bytes_must_agree_within_and_between_sessions(self, custom_control):
        baseline = self.root / "base.answer"
        slowdown = self.root / "slow.answer"
        slowdown.write_bytes(b"42 ")
        calls = self.root / "calls"
        self.study("--session", "reference-1", error="control did not preserve the result for solver/a")
        assert not calls.exists()
        assert self.study("--report")["completed_sessions"] == []

        slowdown.write_bytes(b"42\n")
        first = self.study("--resume", "--session", "reference-1")
        measured = calls.read_bytes()
        baseline.write_bytes(b"42 ")
        slowdown.write_bytes(b"42 ")
        self.study("--resume", "--session", "reference-2", error="result controls differ between sessions")
        assert calls.read_bytes() == measured
        assert self.study("--report") == first
        baseline.write_bytes(b"42\n")
        slowdown.write_bytes(b"42\n")
        assert self.study("--resume", "--session", "reference-2")["reference_verified"]

    def test_input_changed_during_measurement_can_be_restored_and_retried(self):
        workload = self.root / "workload.dat"
        workload.write_bytes(b"one")
        self.plan["inputs"].append(workload.name)
        first = self.study("--session", "reference-1")
        retained = self.root / "sessions/unit-reference-1.json"
        original = retained.read_bytes()
        (self.root / "next-input").write_bytes(b"two")
        self.study("--resume", "--session", "reference-2", error="inputs changed during the session")
        assert workload.read_bytes() == b"two"
        assert retained.read_bytes() == original
        assert self.study("--report") == first
        workload.write_bytes(b"one")
        assert self.study("--resume", "--session", "reference-2")["reference_verified"]

    def test_reference_must_be_distinguishable_from_trial_and_no_slowdown(self, subtests):
        for changes, diagnostic in (
            ({"reference": {"warmup": 4, "measurement": 5.0000000001}}, "require a longer measurement"),
            ({"reference-tolerance": self.plan["target-slowdown"]}, "must leave a strictly positive slowdown"),
        ):
            with subtests.test(changes=changes), temporary_mapping(self.plan, changes):
                self.study("--session", "reference-1", error=diagnostic)
                assert not (self.root / "sessions").exists()
                assert not (self.root / "calls").exists()

    def test_trials_resume_and_offline_report(self):
        git_project = os.environ.get("RRT_TEST_CALIBRATION_PROJECT", "")
        if git_project:
            # Use the real, installed tooling environment with private declarations
            # and evidence. No test writes to the original Git-pinned consumer.
            for name in ("pyproject.toml", "uv.lock"):
                (self.root / name).write_bytes((Path(git_project) / name).read_bytes())
            self.runtime_env["UV_PROJECT_ENVIRONMENT"] = str(Path(git_project) / ".venv")
        first = self.study("--session", "reference-1")
        assert not first["reference_verified"]
        assert first["completed_sessions"] == ["reference-1"]
        if git_project:
            assert first["identity"]["supplier"]["revision"] == os.environ["RRT_TEST_CALIBRATION_COMMIT"]
            self.cli("performance", "release", "absent.toml", "--release-intent", error="published registry dependency")
            self.cli("release", "dependencies", error="published registry dependency")
        self.study("--resume", "--session", "trial-1", error="next independent session is reference-2")
        (self.root / "interrupt").touch()
        self.study("--resume", "--session", "reference-2", error="exit status 5")
        (self.root / "interrupt").unlink()
        assert self.study("--report") == first
        assert self.study("--resume", "--session", "reference-2")["reference_verified"]
        for session in ("trial-1", "trial-2"):
            last = self.study("--resume", "--session", session)
        assert Counter([(row["protocol"], row["family"]) for row in last["estimates"]]) == Counter([("current", "solve"), ("short", "solve")])
        for row in last["estimates"]:
            control, slowdown = row["rates"]["control"], row["rates"]["slowdown"]
            assert (control["count"], slowdown["count"], control["sessions"], slowdown["sessions"]) == (0, 2, 2, 2)
            assert control["upper"] == pytest.approx(0.6576197725, abs=5e-8, rel=0)
            assert slowdown["lower"] == pytest.approx(0.3423802275, abs=5e-8, rel=0)
            assert row["decision"] == "inconclusive"
            assert control["wall_ns"] > 0
        before = (self.root / "calls").read_bytes()
        assert self.study("--resume", "--session", "trial-2") == last
        (self.root / "harness.py").unlink()
        assert self.study("--report") == last
        assert (self.root / "calls").read_bytes() == before
        assert len(before.splitlines()) == 2 * 2 * 2 + 1 + 2 * 2 * 2 * 2 * 2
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
        case = record["unit"]["observations"][0]["sample"]["cases"][0]
        sample = json.loads(base64.b64decode(case["sample"]))
        sample["times"] = [2 * t for t in sample["times"]]
        case["sample"] = base64.b64encode(deterministic_json(sample)).decode("ascii")
        reject_record(record, "median differs from raw sample")
        for timestamp in (None, "not-a-time", "2026-01-01T00:00:00-05:00"):
            record = json.loads(original)
            observation = record["unit"]["observations"][0]
            if timestamp is None:
                del observation["started"]
            else:
                observation["started"] = timestamp
            reject_record(record, "invalid calibration start timestamp")
        record = json.loads(original)
        for proof, diagnostic in ((b"", "missing calibration result control"), (b"43", "result controls differ between sessions")):
            record["unit"]["control_outputs"]["solver/a"] = base64.b64encode(proof).decode("ascii")
            reject_record(record, diagnostic)
        path.write_bytes(original)
        self.plan["seed"] += 1
        self.study("--report", error="plan or supplier differs from checkpoint")
        self.plan["seed"] -= 1
        assert self.study("--report") == last
        path.unlink()
        self.study("--report", error="missing earlier independent calibration session")

    @pytest.fixture
    def unstable_cases(self):
        def write(*names):
            # A drift from 95 to 105 ns per iteration and no slowdown for both arms of the selected cases.
            sample = {"iters": [2] * 10, "times": [190] * 5 + [210] * 5, "median": 100}
            self.write_samples({name: {"base": sample, "slow": sample} for name in names})

        return write

    def test_family_qualification_preserves_reference_evidence_and_trial_order(self, unstable_cases):
        from research_repo_tools.calibration_plan import Study, parse
        from research_repo_tools.evidence import deterministic_json

        cases = self.plan["cases"]
        cases[1]["family"] = "other"
        cases.append(cases[1] | {"id": "solver/c"})
        self.plan.update({"qualification": "family", "max-false-alarm": 0.7, "min-detection": 0.3})
        unstable_cases("solver/b")
        first = self.study("--session", "reference-1")
        study = parse((self.root / "study.toml").read_bytes())
        assert isinstance(study, Study)
        assert not any(family["eligible"] for family in first["families"].values())
        self.write_samples()
        second = self.study("--resume", "--session", "reference-2")
        assert not second["reference_verified"]
        assert second["families"]["solve"] == dict(reference_verified=True, eligible=True, failures=[])
        other = second["families"]["other"]
        assert not other["eligible"]
        assert not other["reference_verified"]
        (failure,) = other["failures"]
        assert (failure["case"], failure["session"], failure["failed"]) == ("solver/b", "reference-1", ["slowdown", "drift"])
        assert failure["slowdown"] == 0
        assert failure["drift"] == pytest.approx(210 / 190 - 1, abs=5e-8, rel=0)
        journal = self.root / "sessions"
        retained = {path: path.read_bytes() for path in journal.glob("unit-reference-*.json")}
        assert len(retained) == 2
        for session in ("trial-1", "trial-2"):
            result = self.study("--resume", "--session", session)
            trial = json.loads((journal / f"unit-{session}.json").read_bytes())["unit"]
            assert set(trial["control_outputs"]) == {"solver/a"}
            expected = [(p.protocol, p.case.id, p.kind, arm) for p in study.schedule(session) if p.case.family == "solve" for arm in p.order]
            assert [(o["protocol"], o["case"], o["kind"], o["arm"]) for o in trial["observations"]] == expected
        for row in result["estimates"]:
            good = row["family"] == "solve"
            assert row["decision"] == ("meets-targets" if good else "inconclusive")
            for kind, rate in row["rates"].items():
                assert rate["sessions"] == (2 if good else 0)
                assert rate["count"] == (2 if good and kind == "slowdown" else 0)
        assert {path: path.read_bytes() for path in retained} == retained
        (self.root / "harness.py").unlink()
        assert self.study("--report") == result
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

    def test_all_or_no_families_qualify(self, subtests, unstable_cases):
        self.plan["cases"][1]["family"] = "other"
        self.plan["qualification"] = "family"
        for checkpoint, eligible in (("all", True), ("none", False)):
            with subtests.test(checkpoint=checkpoint):
                if not eligible:
                    unstable_cases("solver/a", "solver/b")
                study = partial(self.study, checkpoint=checkpoint)
                study("--session", "reference-1")
                report = study("--resume", "--session", "reference-2")
                assert report["reference_verified"] == eligible
                assert [row["eligible"] for row in report["families"].values()] == [eligible, eligible]
                if eligible:
                    report = study("--resume", "--session", "trial-1")
                else:
                    study("--resume", "--session", "trial-1", error="did not verify")
                for estimate in report["estimates"]:
                    assert [r["sessions"] for r in estimate["rates"].values()] == [int(eligible)] * 2
                assert study("--report") == report

    @pytest.fixture
    def native_criterion(self, monkeypatch):
        """Compile the installed adapter once for ordinary and calibrated runs."""
        monkeypatch.delenv("RRT_CALIBRATION_SETTINGS", raising=False)
        monkeypatch.delenv("CARGO_CRITERION_PORT", raising=False)
        crate = shutil.copytree(FIXTURES / "criterion-calibration", self.root / "native")
        adapter = "native/benches/support/calibration.rs"
        subprocess.run(
            [sys.executable, "-I", "-m", "research_repo_tools", "templates", "criterion-calibration.rs", "--output", adapter],
            cwd=self.root,
            check=True,
            timeout=30,
        )
        build = ("--bench", "control", "--locked", "--manifest-path", str(crate / "Cargo.toml"), "--target-dir", str(self.root / "build"))
        subprocess.run(["cargo", "clippy", *build, "--", "-Dwarnings"], cwd=self.root, check=True, timeout=240)
        artifacts = subprocess.check_output(["cargo", "build", *build, "--message-format=json"], cwd=self.root, timeout=240)
        (binary,) = (
            Path(record["executable"])
            for line in artifacts.splitlines()
            if (record := json.loads(line)).get("executable") and record["target"]["kind"] == ["bench"] and record["target"]["name"] == "control"
        )
        return binary

    def test_native_criterion_adapter(self, monkeypatch, native_criterion, subtests, custom_control):
        binary = native_criterion
        crate = self.root / "native"
        output = self.root / "ordinary results"
        monkeypatch.setenv("CRITERION_HOME", str(output))

        def invoke(*args, extra_env):
            return subprocess.run(args, cwd=self.root, env=os.environ | extra_env, capture_output=True, timeout=30)

        # Keep the exported implementation within the concrete-error contract enforced by benchmark consumers.
        assert (
            re.search(
                r"Box\s*<\s*dyn\s+(?:std::error::)?Error|&\s*dyn\s+(?:std::error::)?Error|anyhow::Error",
                (crate / "benches/support/calibration.rs").read_text(encoding="utf-8"),
            )
            is None
        )
        listing = subprocess.check_output([binary, "--list"], cwd=self.root, timeout=30)
        assert set(listing.strip().splitlines()) == {b"solver/a: benchmark", b"solver/another: benchmark"}
        discovery = DiscoveryPlan((DiscoveryCommand("control", (str(binary), "--list"), timeout=30),))
        assert discover_inventory(self.root, discovery).expected == ("solver/a", "solver/another")
        assert b"Testing solver/another" in subprocess.check_output([binary, "--test"], cwd=self.root, timeout=30)
        receipt = self.root / "settings.json"
        recording = {"RRT_CALIBRATION_SETTINGS": str(receipt)}
        malformed = invoke(binary, "--bench", "--noplot", "--exact", "--", "solver/a", extra_env=recording)
        assert malformed.returncode != 0
        assert b"missing calibration option --warm-up-time" in malformed.stderr
        assert not receipt.exists()
        selected = ("--exact", "--", "solver/a")
        benchmark = (str(binary), "--bench", "--noplot", "--save-baseline", "v1.2.3")
        monkeypatch.setattr(measurement, "resolve_revision", lambda root, reference: "a" * 40)
        for verbose in (False, True):
            with subtests.test(verbose=verbose), monkeypatch.context() as environment:
                directory = self.root / "verbose results" if verbose else output
                environment.setenv("CRITERION_HOME", str(directory))
                flags = ("--verbose",) if verbose else ()
                plan = measurement.MeasurementConfig(
                    (*benchmark, *flags, *selected),
                    ("native/benches/control.rs",),
                    ("native/Cargo.lock", "native/benches/support/calibration.rs"),
                    criterion_dir=directory.name,
                    probes=(("python", (sys.executable, "--version")),) if verbose else (),
                    timeout=30,
                )
                sample, provenance = measurement.measure_checkout(self.root, plan, "v1.2.3", mode="tag")
                raw = json.loads((directory / "solver/a/new/estimates.json").read_bytes())["median"]
                bounds = raw["confidence_interval"]
                interval = ConfidenceInterval(bounds["lower_bound"], bounds["upper_bound"], 0.9)
                assert sample == Sample((("solver/a", Estimate(raw["point_estimate"], interval)),))
                context = dict(provenance.context)
                assert context["fingerprint-schema"] == "research-repo-tools/files/v1"
                assert context["source-inventory"] == '["native/benches/control.rs"]'
                if verbose:
                    assert context["tool.python"].startswith('"Python 3.')
                with pytest.raises(ValueError, match="already exists"):
                    measurement.measure_checkout(self.root, plan, "v1.2.3", mode="tag")

        def check_ordinary_sample():
            # Criterion owns both copies, including the raw outlier data.
            policy = CompletePolicy(("solver/a",), sampling=UniformCount(12), confidence_level=0.9)
            files = ("benchmark.json", "estimates.json", "sample.json", "tukey.json")
            (case,) = validate_saved_sample(output, "v1.2.3", policy, raw_files=files).cases
            assert case.storage_path == "solver/a"
            assert len(json.loads(case.sample)["iters"]) == 12
            assert json.loads(case.estimates)["median"]["confidence_interval"]["confidence_level"] == 0.9

        check_ordinary_sample()

        settings_args = ("--warm-up-time", "0.007", "--measurement-time", "0.02", "--sample-size", "10", "--nresamples", "1500", "--confidence-level", "0.93")
        if os.name == "posix":
            invalid_text = invoke(binary, "--apply-only", b"\xff", *settings_args, *selected, extra_env=recording)
            assert invalid_text.returncode != 0 and b'Settings("calibration arguments must be valid Unicode")' in invalid_text.stderr
            assert b"Calibration cause:" not in invalid_text.stderr
            assert not receipt.exists()
            # Force a partial JSON write in the child without limiting the test runner.
            failed = invoke(sys.executable, "-I", "harness.py", "limit-file", binary, "--apply-only", *settings_args, *selected, extra_env=recording)
            assert failed.returncode != 0 and b"Record(" in failed.stderr, failed.stderr
            assert b"Calibration cause:" in failed.stderr
            assert not receipt.exists()
        calibrated = invoke(*benchmark, *settings_args, *selected, extra_env=recording)
        assert calibrated.returncode == 0, calibrated.stderr
        assert re.search(rb"Benchmarking solver/a: Warming up for 7(?:\.0+)? ms\b", calibrated.stderr)
        retained = receipt.read_bytes()
        assert json.loads(retained)["warmup_ns"] == 7_000_000
        collision = invoke(*benchmark, *settings_args, *selected, extra_env=recording)
        assert collision.returncode != 0 and b"Create(" in collision.stderr
        recovered = invoke(*benchmark, *settings_args, *selected, extra_env=recording | {"FIXTURE_RECOVER_COLLISION": "1"})
        assert recovered.returncode == 0 and b"Recovered existing settings for solver/a" in recovered.stderr, recovered.stderr
        assert re.search(rb"Benchmarking solver/a: Warming up for 5(?:\.0+)? ms\b", recovered.stderr)
        assert receipt.read_bytes() == retained
        check_ordinary_sample()

        self.plan.update(
            {
                "cases": [{"id": "solver/a", "family": "solve", "baseline": [str(binary)], "slowdown": [str(binary)]}],
                "protocols": {"current": {"warmup": 0.005, "measurement": 0.01}, "short": {"warmup": 0.004, "measurement": 0.008}},
                "reference": {"warmup": 0.007, "measurement": 0.02},
                "resamples": 1500,
                "confidence": 0.93,
            }
        )
        report = self.study("--session", "reference-1")
        assert self.study("--report") == report
        unit = json.loads((self.root / "sessions" / "unit-reference-1.json").read_bytes())["unit"]
        assert len(unit["observations"]) == 2
        for arm in unit["observations"]:
            assert arm["effective_settings"] == dict(
                case="solver/a", warmup_ns=7000000, measurement_ns=20000000, sample_size=10, resamples=1500, confidence=0.93
            )
            (case,) = arm["sample"]["cases"]
            assert json.loads(base64.b64decode(case["benchmark"]))["full_id"] == "solver/a"
            assert len(json.loads(base64.b64decode(case["sample"]))["iters"]) == 10
            assert json.loads(base64.b64decode(case["estimates"]))["median"]["confidence_interval"]["confidence_level"] == 0.93

    def test_cargo_targets_become_runnable_only_after_both_arms_are_bound(self):
        from research_repo_tools.calibration_plan import CargoStudy, parse

        self.plan["cargo"] = {"targets": {"case": {"package": "fixture", "bench": "control"}}, "baseline": {}, "slowdown": {}}
        self.plan["cases"] = [{"id": "solver/a", "family": "solver", "target": "case"}]
        parsed = parse(tomli_w.dumps(self.plan).encode())
        assert isinstance(parsed, CargoStudy)
        with pytest.raises(ValueError):
            parsed.bind_artifacts({"baseline": {"case": "built/base"}, "slowdown": {}})
        study = parsed.bind_artifacts({"baseline": {"case": "built/base"}, "slowdown": {"case": "built/slow"}})
        (pair,) = study.schedule("reference-1")
        assert study.argv(pair, "baseline")[0] == "built/base"
        assert study.argv(pair, "comparison")[0] == "built/slow"

    @pytest.mark.parametrize("source", ["configuration", "baseline", "slowdown"])
    def test_cargo_calibration_rejects_redirected_locks_before_native_work(self, monkeypatch, source):
        from research_repo_tools import calibration, calibration_cargo

        (self.root / "Cargo.toml").write_bytes(b'[package]\nname="fixture"\nversion="0.1.0"\n')
        (self.root / "Cargo.lock").write_bytes(b"version = 4\n")
        self.plan["cargo"] = {"targets": {"case": {"package": "fixture", "bench": "control"}}, "baseline": {}, "slowdown": {}}
        self.plan["cases"] = [{"id": "solver/a", "family": "solver", "target": "case"}]
        monkeypatch.setenv("CARGO_HOME", str(self.root / "cargo home"))
        if source == "configuration":
            config = self.root / ".cargo"
            config.mkdir()
            (config / "config.toml").write_bytes(b'include = ["redirect.toml"]\n')
            (config / "redirect.toml").write_bytes(b'[resolver]\nlockfile-path = "elsewhere/Cargo.lock"\n')
        else:
            name = "CARGO_RESOLVER_LOCKFILE_PATH" if source == "baseline" else "cargo_resolver_lockfile_path"
            self.plan["cargo"][source]["env"] = {name: "elsewhere/Cargo.lock"}
        (self.root / "study.toml").write_bytes(tomli_w.dumps(self.plan).encode())

        def unexpected(*args, **kwargs):
            pytest.fail("native command attempted with an untracked lockfile")

        monkeypatch.setattr(calibration_cargo, "resolve_executable", lambda *args, **kwargs: Path(sys.executable))
        monkeypatch.setattr(calibration_cargo, "capture", unexpected)
        with pytest.raises(ValueError, match=r"workspace Cargo\.lock"):
            calibration.calibrate(self.root, "study.toml", "sessions", session=None, resume=False, series=True)
        assert not (self.root / "sessions").exists()
        assert not list(self.root.glob("sessions.cargo-*"))

    def test_cargo_build_that_changes_an_input_discards_its_artifacts(self):
        (self.root / "Cargo.toml").write_bytes(b'[package]\nname="fixture"\nversion="0.1.0"\nedition="2024"\n')
        (self.root / "Cargo.lock").write_bytes(b'version = 4\n[[package]]\nname = "fixture"\nversion = "0.1.0"\n')
        (self.root / "benches").mkdir()
        # Cargo supplies the harness. The changed input must stop the study before it runs.
        (self.root / "benches/control.rs").touch()
        shutil.copyfile(FIXTURES / "rust/calibration_build.rs", self.root / "build.rs")
        workload = self.root / "workload.dat"
        workload.write_bytes(b"original")
        self.plan["cargo"] = {"targets": {"case": {"package": "fixture", "bench": "control"}}, "profile": "dev", "baseline": {}, "slowdown": {}}
        self.plan["cases"] = [{"id": "solver/a", "family": "solver", "target": "case"}]
        self.plan["inputs"] = ["workload.dat"]
        self.study("--series", error="calibration inputs changed during the Cargo build")
        assert workload.read_bytes() == b"changed"
        assert not (self.root / "sessions").exists()
        assert list(self.root.glob("sessions.cargo-*")) == []

    def test_cargo_series_with_two_native_oracles(self):
        from research_repo_tools.changelog import template

        source = FIXTURES / "criterion-calibration"
        shutil.copytree(source, self.root, dirs_exist_ok=True)
        adapter = "benches/support/calibration.rs"
        (self.root / adapter).parent.mkdir(exist_ok=True)
        (self.root / adapter).write_bytes(template("criterion-calibration.rs").encode())
        self.plan.update(
            {
                "cargo": {
                    # The default bench profile inherits trim-paths from release.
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
        mismatch = self.root / "mismatch"
        mismatch.touch()
        self.study("--series", error="control did not preserve the result for square/seven", timeout=480)
        assert self.study("--report")["completed_sessions"] == []
        mismatch.unlink()
        initial = self.study("--resume", "--session", "reference-1")
        identity = initial["identity"]
        paths = [self.root / path for arm in identity["cargo_artifacts"].values() for path in arm.values()]
        assert len(set(paths)) == 4
        for path in paths:
            executable = identity["executables"][path.relative_to(self.root).as_posix()]
            assert executable["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        unit = self.root / "sessions/unit-reference-1.json"
        retained = unit.read_bytes()
        proofs = json.loads(retained)["unit"]["control_outputs"]
        assert {k: base64.b64decode(v) for k, v in proofs.items()} == {"solver/a": b"42", "square/seven": b"49"}
        binary = paths[0]
        original = binary.rename(binary.with_suffix(".original"))
        shutil.copy2(original, binary)
        with binary.open("ab") as stream:
            stream.write(b"changed")
        self.study("--resume", "--series", error="checkpoint identity changed (executables)")
        original.replace(binary)
        mismatch.touch()
        for arm, answer in (("baseline", b"49"), ("slowdown", b"50")):
            square = self.root / identity["cargo_artifacts"][arm]["square"]
            result = subprocess.run(
                [square, "--answer", "square/seven"], cwd=self.root, env=self.runtime_env | {"FIXTURE_ORACLE": "1"}, capture_output=True, check=True, timeout=30
            )
            assert result.stdout.splitlines() == [b"RESULT square/seven " + answer]
        self.study("--resume", "--series", error="control did not preserve the result for square/seven")
        mismatch.unlink()
        final = self.study("--resume", "--series")
        assert unit.read_bytes() == retained
        assert final["completed_sessions"] == ["reference-1", "reference-2"]
        assert not any(row["eligible"] for row in final["families"].values())
        assert not list(unit.parent.glob("unit-trial*"))
        for path in paths:
            path.unlink()
        assert self.study("--report") == final

    def test_series_checks_host_before_each_new_session(self, unstable_cases):
        probe = [sys.executable, "-I", "harness.py", "host", "--answer", "ready"]
        self.plan["series"] = {"readiness": [{"command": probe, "matches": "quiet"}], "consecutive": 2, "interval": 0.01, "timeout": 5}
        self.plan["qualification"] = "family"
        self.plan["cases"][1]["family"] = "unqualified"
        unstable_cases("solver/b")
        ready = self.root / "host.answer"
        self.study("--series", error="exit status")
        assert not (self.root / "calls").exists()
        ready.write_bytes(b"quiet")
        report = self.study("--series", "--resume")
        assert report["completed_sessions"] == ["reference-1", "reference-2", "trial-1", "trial-2"]
        for name in report["completed_sessions"]:
            record = json.loads((self.root / f"sessions/unit-{name}.json").read_bytes())["unit"]
            assert record["host_readiness"] == [["quiet"]] * 2
            assert set(record["control_outputs"]) == ({"solver/a"} if name.startswith("trial-") else {"solver/a", "solver/b"})
        ready.unlink()
        assert self.study("--series", "--resume") == report

    def test_effective_settings_and_representable_plan_are_required(self):
        self.plan["min-detection"] = 0
        self.study("--session", "reference-1", error="min-detection must be a finite positive number")
        self.plan.update({"min-detection": 0.9, "max-false-alarm": 0})
        self.plan["confidence"] = 1e-20
        self.study("--session", "reference-1", error="invalid calibration confidence")
        self.plan["confidence"] = 0.95
        for seconds in (1e-20, 1e25):
            self.plan["protocols"]["short"]["warmup"] = seconds
            self.study("--session", "reference-1", error="representable Rust Duration")
        assert not (self.root / "sessions").exists()
        self.plan["protocols"]["short"]["warmup"] = 1
        self.write_samples(base=1e-200, slow=1e200)
        self.study("--session", "reference-1", error="calibration median ratio must be a finite positive number")
        assert self.study("--report")["completed_sessions"] == []
        self.write_samples()
        (self.root / "missing-settings").touch()
        self.study("--resume", "--session", "reference-1", error="did not record effective Criterion settings")
        (self.root / "missing-settings").unlink()
        (self.root / "fixed-window").touch()
        self.study("--resume", "--session", "reference-1", error="effective Criterion settings for")
        assert self.study("--report")["completed_sessions"] == []
        (self.root / "fixed-window").unlink()
        assert self.study("--resume", "--session", "reference-1")["completed_sessions"] == ["reference-1"]

    def test_control_exit_and_timeout_release_descendant_workloads(self):
        shutil.copyfile(FIXTURES / "performance_control.py", self.root / "control.py")
        del self.plan["native-control"]
        self.plan.update({"control": [sys.executable, "-I", "control.py"], "timeout": 2})
        modes = [("timeout", "timed out"), ("exit-early", "exit status 5")]
        if os.name == "posix":
            modes.append(("interrupt-launcher", "exit status -9"))
        try:
            for mode, diagnostic in modes:
                (self.root / mode).touch()
                self.study("--session", "reference-1", checkpoint="journal-" + mode, error=diagnostic)
                assert (self.root / "ready").is_file(), f"{mode} workload must have acquired the database lock"
                with closing(sqlite3.connect(self.root / "workload.db", timeout=0)) as probe:
                    probe.execute("BEGIN EXCLUSIVE")
                assert not (self.root / ("journal-" + mode) / "unit-reference-1.json").exists()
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
            pytest.skip("POSIX process group lifecycle")
        from research_repo_tools._calibration_process import _wait_for_posix_group

        with subprocess.Popen([sys.executable, "-I", "-S", FIXTURES / "process_command.py", "exit", "0"], start_new_session=True) as worker:
            exited = os.waitid(os.P_PID, worker.pid, os.WEXITED | os.WNOWAIT)
            assert exited is not None
            assert exited.si_pid == worker.pid
            _wait_for_posix_group(worker.pid)

    def test_linux_zombie_leader_with_live_threads_keeps_group_active(self):
        from research_repo_tools._calibration_process import _only_exited_members

        other = b"123 R 3\n"
        exited = b"456 Zs 1\n"
        assert _only_exited_members(other + exited, 456, linux=True)
        assert not _only_exited_members(other, 456, linux=True)
        assert not _only_exited_members(exited + b"456 Zl 2\n", 456, linux=True)
        assert not _only_exited_members(exited + b"456 S 1\n", 456, linux=True)

    def test_family_decision_counts_sessions_and_requires_stability(self, subtests):
        from dataclasses import replace

        from research_repo_tools.calibration_analysis import Result, qualify, report
        from research_repo_tools.calibration_plan import Study, parse

        self.plan.update({"max-false-alarm": 0.7, "min-detection": 0.3})
        study = parse(tomli_w.dumps(self.plan).encode())
        assert isinstance(study, Study)
        windows = dict(study.settings.protocols)
        immutable = replace(study.settings, protocols=windows)
        windows.clear()
        assert immutable.protocols == study.settings.protocols
        with pytest.raises(ValueError, match="longer measurement"):
            replace(immutable, reference=immutable.protocols["short"])
        with pytest.raises(ValueError, match="reference tolerance"):
            replace(immutable, tolerance=immutable.target)
        rows = [
            Result(session, pair.protocol, pair.case.family, pair.case.id, pair.kind, 1.05 if pair.kind == "slowdown" else 1.0, 0.0, 3)
            for session in study.settings.sessions
            for pair in study.schedule(session)
        ]

        def score(observations):
            estimates = report(study, observations, list(study.settings.sessions))["estimates"]
            assert isinstance(estimates, list)
            assert Counter([(row["protocol"], row["family"]) for row in estimates]) == Counter([("current", "solve"), ("short", "solve")])
            return estimates

        for row in score(rows):
            assert row["decision"] == "meets-targets"
        mixed = [replace(row, ratio=1.05 if row.kind == "control" else 1.0) if row.case == "solver/a" and row.session == "trial-2" else row for row in rows]
        for result in score(mixed):
            assert result["decision"] == "inconclusive"
            assert [(rate["count"], rate["sessions"]) for rate in result["rates"].values()] == [(1, 2), (1, 2)]
        for row in score([replace(row, drift=0.04) if row.session == "trial-1" else row for row in rows]):
            assert row["decision"] == "inconclusive"
        edge = replace(study, settings=replace(study.settings, target=0.25, tolerance=0.24999999999999997))
        inclusive = replace(study, settings=replace(study.settings, target=0.16, tolerance=0.02))
        # The upper boundary exceeds binary64, but the lower limit still applies.
        large = replace(study, settings=replace(study.settings, target=1.5e308, tolerance=5e307))
        references = [row for row in rows if row.protocol == "reference"]
        for plan, ratio, expected in (
            (large, sys.float_info.max, study.families),
            (large, 9e307, frozenset()),
            (inclusive, 114 / 100, study.families),
            (inclusive, math.nextafter(114 / 100, 0), frozenset()),
            (study, 104 / 100, study.families),
            (study, 106 / 100, study.families),
            (study, math.nextafter(1.04, 0), frozenset()),
            (study, math.nextafter(1.06, math.inf), frozenset()),
            (edge, 1.0, frozenset()),
            (edge, 1.25, edge.families),
        ):
            with subtests.test(ratio=ratio):
                assert qualify(plan, [replace(row, ratio=ratio) for row in references]).verified == expected
        tiny_threshold = report(replace(study, settings=replace(study.settings, threshold=1e-20)), rows, list(study.settings.sessions))["estimates"]
        assert isinstance(tiny_threshold, list)
        for estimate in tiny_threshold:
            assert estimate["rates"]["control"]["count"] == 0

        # For zero alarms, Wilson's upper endpoint solves n * u / (1 - u) = z².
        # Recover the requested normal tail independently via the Gaussian integral.
        for confidence in (2**-52 * 1.25, 0.95, 1 - 3 * 2**-53):
            with subtests.test(confidence=confidence):
                estimates = report(replace(study, settings=replace(study.settings, confidence=confidence)), rows, list(study.settings.sessions))["estimates"]
                assert isinstance(estimates, list)
                for estimate in estimates:
                    upper = estimate["rates"]["control"]["upper"]
                    z = math.sqrt(study.settings.trials * upper / (1 - upper))
                    if confidence < 0.5:
                        assert math.erf(z / math.sqrt(2)) == pytest.approx(confidence, rel=1e-12, abs=0)
                    else:
                        assert math.erfc(z / math.sqrt(2)) == pytest.approx(1 - confidence, rel=1e-12, abs=0)

    @pytest.fixture
    def raw_samples(self):
        def configure(observations):
            self.plan["cases"] = [self.plan["cases"][0] | {"id": name} for name in observations]
            self.plan["sample-size"] = len(observations["solver/a"]["base"]["iters"])
            self.plan["inputs"].append("samples.json")
            self.write_samples(observations)

        return configure

    def test_stale_median_cannot_qualify_identical_raw_arms(self, raw_samples):
        # The odd sample has exactly one central observation at 100 ns/iteration.
        iters = list(range(1, 12))
        costs = [99, 101] * 5 + [100]
        sample = {"iters": iters, "times": [t * n for t, n in zip(costs, iters, strict=True)]}
        arms = {"base": sample | {"median": 100}, "slow": sample | {"median": 105}}
        raw_samples({"solver/a": arms})
        self.study("--session", "reference-1", error="solver/a: Criterion median differs from raw sample")
        assert self.study("--report")["completed_sessions"] == []

    def test_equivalent_even_median_rounding_gives_identical_arm_timings(self, raw_samples):
        # Interpolating 0.2 + (1.0 - 0.2) * 0.5 rounds one ULP above
        # the correctly rounded average of the same two binary64 inputs.
        sample = {"iters": [1] * 12, "times": [0.2, 1.0] * 6}
        arms = {"base": sample | {"median": 0.6}, "slow": sample | {"median": 0.6000000000000001}}
        raw_samples({"solver/a": arms})
        (pair,) = self.study("--session", "reference-1")["pairs"]
        assert (pair["ratio"], pair["drift"]) == (1.0, 0.0)

    def test_drift_uses_relative_change_between_medians_of_raw_halves(self, raw_samples):
        self.plan["max-drift"] = 0.05
        samples = {
            "solver/a": [100] * 6 + [105] * 6,
            "solver/b": [100] * 6 + [95] * 6,
            "solver/c": [1e308, 1.2e308] * 3 + [1.2e308, 1e308] * 3,
        }
        medians = {"solver/a": 102.5, "solver/b": 97.5, "solver/c": 1.1e308}
        observations = {}
        for case, costs in samples.items():
            iters = [1] * 12 if case == "solver/c" else list(range(1, 13))
            observations[case] = {
                mode: {"iters": iters, "times": [cost * factor * n for cost, n in zip(costs, iters, strict=True)], "median": medians[case] * factor}
                for mode, factor in (("base", 1), ("slow", 1.05))
            }
        raw_samples(observations)
        first = self.study("--session", "reference-1")
        assert {row["case"]: row["drift"] for row in first["pairs"]} == {"solver/a": 0.05, "solver/b": 0.05, "solver/c": 0.0}
        assert all(row["ratio"] == pytest.approx(1.05, rel=5e-16, abs=0) for row in first["pairs"])
        assert self.study("--resume", "--session", "reference-2")["reference_verified"]

    def test_result_and_reference_controls(self, custom_control):
        self.plan["cases"][1]["family"] = "other"
        slow = self.plan["cases"][0]["slowdown"]
        (self.root / "incorrect.answer").write_bytes(b"41\n")
        slow[-1] = "incorrect"
        self.study("--session", "reference-1", error="exit status")
        assert not (self.root / "calls").exists()
        slow[-1] = "base"
        self.study("--resume", "--session", "reference-1", error="checkpoint identity changed")
        study = partial(self.study, checkpoint="invalid")
        study("--session", "reference-1")
        result = study("--resume", "--session", "reference-2")
        assert not result["reference_verified"]
        assert result["qualification"] == "study"
        assert result["families"]["other"]["reference_verified"]
        assert not result["families"]["other"]["eligible"]
        study("--resume", "--session", "trial-1", error="did not verify")
        assert (self.root / "calls").read_text(encoding="utf-8").count("\n") == 8
