"""Installed availability/resume contracts with native, tiny synthetic workloads."""

import base64
import csv
import hashlib
import io
import json
import math
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
from contextlib import ExitStack, chdir, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from functools import partial
from itertools import batched
from pathlib import Path, PureWindowsPath
from threading import TIMEOUT_MAX, Event, Thread
from types import SimpleNamespace
from typing import Any, cast, get_type_hints, override
from uuid import UUID

import pytest
import tomli_w

from research_repo_tools import scheduled_runs, suite_runs, trial_schedule
from research_repo_tools.archives import ArchiveLimits, extract_archive
from research_repo_tools.benchmark_reuse import ReusePolicy, parse_reuse_policy, plan_reuse_archive, serialize_reuse_policy, verify_reuse_archive
from research_repo_tools.benchmark_series import BenchmarkSeries, PublishedWorkloads, SeriesBaseline, SeriesHistory, SeriesPair, series_contract
from research_repo_tools.candidate_publication import plan_candidate_publication
from research_repo_tools.candidate_reuse import (
    CandidatePolicy,
    acquisition_assertion_digest,
    parse_candidate_policy,
    plan_candidate_archive,
    serialize_candidate_policy,
    verify_candidate_archive,
    verify_candidate_release,
)
from research_repo_tools.cli import main, parser
from research_repo_tools.common_measurement import DiscoveredSeries, DiscoveryPolicy, _validate_phase_identity, validate_run_policy
from research_repo_tools.complete_runs import RUN_SCHEMA_V7, CompletePolicy, PerCaseCounts, UniformCount, render_run, run_identity, validate_run_evidence
from research_repo_tools.evidence import Evidence, deterministic_json, parse_evidence, serialize_evidence
from research_repo_tools.measurement import load_measurement, measure_pair
from research_repo_tools.measurement_checkpoints import Checkpoint, open_checkpoint
from research_repo_tools.performance_acquisition import measure_and_retain
from research_repo_tools.performance_progress import ProgressReporter
from research_repo_tools.process import format_exception_diagnostics, run_command, run_command_live
from research_repo_tools.publication import MarkerPair, plan_publication, publish_publication
from research_repo_tools.publication_config import load_publication
from research_repo_tools.release_assets import ReleaseTarget, require_release_checkout
from research_repo_tools.release_evidence import CargoArchivePolicy, SignedSourcePolicy
from research_repo_tools.release_pairs import ExplicitPair, ReleasePair
from research_repo_tools.release_validation import ValidationPolicy
from research_repo_tools.run_presentation import RunLayout, RunRow, RunTableStyle, SeriesSelection, render_run_ratios, render_run_table, serialize_run_csv
from research_repo_tools.run_reports import load_run_report_plan
from research_repo_tools.scheduled_runs import ScheduledRun, parse_scheduled_run, select_trial
from research_repo_tools.source_exports import _git as original_git_query
from research_repo_tools.source_exports import export_source
from research_repo_tools.suite_measurement import SuiteMeasurementPlan, measure_suites, parse_suite_plan
from research_repo_tools.suite_runs import SuiteRun, SuiteRunMode, comparison_incompatibilities, parse_suite_run
from research_repo_tools.trial_recovery import capture_failed_output, replay_trial
from research_repo_tools.trial_schedule import AlternatingOrder, RandomizedOrder, SequentialOrder, TrialSchedule, parse_schedule
from tests.doubles import Recorder, attribute, deny_stat_once, expected_call, raises, returns, scripted, substitute, temporary_mapping
from tests.fixtures import FIXTURES, commit_fixture_tree, fixture_git, fixture_git_text, link_directory, snapshot
from tests.fixtures.performance_benchmark import sample_files
from tests.fixtures.process_command import COMMAND
from tests.fixtures.suite_acquisition import HOST, PAIR, SUITE_SOURCES, git_model, plan, sources

NATIVE_POLICY = SignedSourcePolicy(
    ValidationPolicy("example/library", ".github/workflows/ci.yml", "CI", (("native", ("Checks",)),)),
    "fixture",
    "evidence",
    ("sign", ("Sign",)),
)


def isolated_retained_acquisition():
    from research_repo_tools.release_backup import acquisition_directory

    owner = acquisition_directory(Path.cwd(), os.environ["REPOSITORY"], os.environ["RELEASE_TAG"])
    assert (owner / "acquisition.sha256").read_text(encoding="ascii").strip() == os.environ["ACQUISITION_DIGEST"]


def observe_exports(observe):
    """Observe each destination on entry while exercising the real export and cleanup."""

    @contextmanager
    def tracked(capture, destination):
        observe(destination)
        with export_source(capture, destination) as directory:
            yield directory

    return substitute("research_repo_tools.suite_measurement.export_source", tracked)


def interrupt_later_measurement(revision: bytes):
    """Stop before the later suite samples the selected revision."""

    def interrupt(command, args=(), **kwargs):
        if args[1:3] == ("later", "measure") and (kwargs["cwd"] / "revision").read_bytes() == revision:
            raise KeyboardInterrupt
        return run_command_live(command, args, **kwargs)

    return substitute("research_repo_tools.common_measurement.run_command_live", interrupt)


def write_run(root, evidence):
    payload, manifest = serialize_evidence(evidence)
    (root / "run.json").write_bytes(payload)
    (root / "evidence.json").write_bytes(manifest)
    return payload, manifest


class AcquisitionCase:
    """Isolate source revisions, host identity, and scheduled measurements for each test."""

    @pytest.fixture(autouse=True)
    def prepare_acquisition_case(self, resources) -> None:
        self.stack = resources
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.log = self.root / "calls.log"
        self.revisions = {"v1.0.0": sources(("shared", "removed", "later"), "old"), "v1.1.0": sources(("shared", "new", "later"), "new")}
        self.stack.enter_context(substitute("research_repo_tools.source_exports._git", git_model(self.revisions)))
        self.stack.enter_context(substitute("research_repo_tools.measurement.capture_host", returns(HOST)))
        self.quiet = ProgressReporter(mode="none")

    @pytest.fixture
    def benchmark_revisions(self):
        program = (FIXTURES / "suite_acquisition.rs").read_bytes()
        for files in self.revisions.values():
            files["bench.rs"] = program
        return self.revisions

    def scheduled_fixture(self, schedule=None, *, outputs=(), working_tree=False, checkpoint=None, selected=None):
        selected = selected or plan(self.log, ("shared",), owner="local")
        selected = replace(selected, schedule=schedule or TrialSchedule(), outputs=outputs)
        evidence = measure_pair(self.root, selected, PAIR, working_tree=working_tree, checkpoint=checkpoint, progress=self.quiet)
        return selected, evidence


class TestSuiteAcquisition(AcquisitionCase):
    @pytest.fixture
    def native_plan(self, benchmark_revisions):
        names = ("shared", "later")
        for files in benchmark_revisions.values():
            revision = files["revision"].decode("ascii")
            point = 5 if revision == "old" else 10
            for suite in names:
                samples = sample_files(f"{suite}/case", [1, 1], point, (point, point))
                files.update({f"samples/{revision}/{suite}/{name}": data for name, data in samples.items()})
        return replace(plan(self.log, names, native=True), schedule=TrialSchedule(1, SequentialOrder()), preparation_storage_bytes=128 * 1024**2)

    def test_separately_compiled_gate_runs_before_sampling_and_remains_bound(self, native_plan, subtests):
        suite = native_plan.suites[0]
        baseline, current = suite.measurement.baseline, suite.measurement.current
        gate = Path(baseline.command[0]).with_stem("check").as_posix()
        compile_both = (sys.executable, str(FIXTURES / "performance_benchmark.py"), "compile")
        suite = replace(
            suite,
            measurement=replace(
                suite.measurement,
                baseline=replace(baseline, gate=(gate, *baseline.gate[1:])),
                current=replace(current, gate=(gate, *current.gate[1:])),
            ),
            compilation=(("baseline", compile_both), ("current", compile_both)),
        )
        native_plan = replace(native_plan, suites=(suite,))
        preflight = ["shared list old", "shared list new", "shared gate old", "shared gate new"]
        for budget, passes in ((native_plan.preparation_storage_bytes, 1), (1, 2)):
            with subtests.test(budget=budget):
                self.log.unlink(missing_ok=True)
                declaration = replace(native_plan, preparation_storage_bytes=budget)
                evidence = measure_pair(self.root, declaration, PAIR, progress=self.quiet)
                validate_run_policy(evidence, declaration, release=True)
                assert self.log.read_text().splitlines() == preflight * passes + ["shared measure old", "shared measure new"]

        self.log.unlink(missing_ok=True)

        def replace_gate_after_execution(command, args=(), **kwargs):
            result = run_command_live(command, args, **kwargs)
            if command == gate and kwargs["cwd"].name == "shared-baseline":
                (kwargs["cwd"] / gate).write_bytes(b"replacement gate bytes")
            return result

        with (
            substitute("research_repo_tools.common_measurement.run_command_live", replace_gate_after_execution),
            pytest.raises(ValueError, match="baseline prepared tool executable changed before measurement"),
        ):
            measure_pair(self.root, native_plan, PAIR, progress=self.quiet)
        assert b" measure " not in self.log.read_bytes()

    def test_retained_native_preparation_uses_each_compiled_phase_once_within_budget(self, native_plan, subtests):
        assert parse_suite_plan(json.loads(deterministic_json(native_plan.document()))) == native_plan
        measured = []
        for budget, passes in ((1, 2), (native_plan.preparation_storage_bytes, 1)):
            with subtests.test(budget=budget):
                self.log.unlink(missing_ok=True)
                events, exports, sizes = [], set(), []

                def observe(event):
                    events.append(event)
                    if event["state"] == "gate" and event["event"] == "finished":
                        sizes.append(sum(path.stat().st_size for root in exports for path in root.rglob("*") if path.is_file()))

                plan_with_budget = replace(native_plan, preparation_storage_bytes=budget)
                with observe_exports(exports.add):
                    evidence = measure_pair(self.root, plan_with_budget, PAIR, progress=ProgressReporter(mode="none", observer=observe))
                first_sample = next(i for i, event in enumerate(events) if event["state"] == "acquisition" and event["event"] == "started")
                setup = 0.0
                calls = self.log.read_bytes().splitlines()
                for suite in ("shared", "later"):
                    for phase, revision in (("baseline", "old"), ("current", "new")):
                        for state in ("compilation", "discovery", "gate"):
                            statuses = [
                                event
                                for event in events
                                if (event["state"], event["suite"], event["phase"]) == (state, suite, phase) and event["event"] in {"started", "finished"}
                            ]
                            assert [event["event"] for event in statuses] == ["started", "finished"] * passes
                            assert statuses[1] in events[:first_sample]
                            for start, finish in batched(statuses, 2, strict=True):
                                setup += finish["elapsed_seconds"] - start["elapsed_seconds"]
                        assert calls.count(f"{suite} measure {revision}".encode()) == 1
                run = parse_suite_run(select_trial(evidence, 1))
                raw = {(suite, phase): sample.cases[0] for suite, phase, sample, _ in run.observations}
                assert len(raw) == 4
                for (suite, phase), case in raw.items():
                    time_value = 5 if phase == "baseline" else 10
                    assert case.full_id == f"{suite}/case"
                    assert json.loads(case.sample)["times"] == [time_value] * 2
                    assert dict(case.raw_files)["tukey.json"] == b"[1, 2, 3, 4]\r\n"
                measured.append((raw, max(sizes)))
                assert all(not export.exists() for export in exports)
                print(
                    f"Prepared fixture: {4 * passes} compilations, {4 * passes} discoveries, {4 * passes} gates, 4 samples, "
                    f"{setup:.3f}s setup, {max(sizes)} peak logical bytes at gate completion",
                    flush=True,
                )
        assert measured[0][0] == measured[1][0]
        assert measured[0][1] < measured[1][1]
        assert measured[1][1] <= native_plan.preparation_storage_bytes

    def test_retained_preparation_rejects_failed_gates_and_duplicate_ownership_before_sampling(self, native_plan, subtests):
        first, later = native_plan.suites
        phase = later.measurement.current
        policy = phase.policy
        assert isinstance(policy, DiscoveryPolicy)
        discovery = policy.discovery.suites[0]
        duplicate = replace(
            phase,
            policy=replace(
                policy,
                discovery=replace(
                    policy.discovery, required=("shared/case",), suites=(replace(discovery, command=(discovery.command[0], "shared", *discovery.command[2:])),)
                ),
            ),
            command=(phase.command[0], "shared", *phase.command[2:]),
        )
        bad_gate = replace(phase, gate=(phase.gate[0], "later", "invalid", str(self.log)))
        for rejected, diagnostic in ((bad_gate, "current preflight gate failed"), (duplicate, "duplicate benchmark ownership in current")):
            with subtests.test(diagnostic=diagnostic):
                self.log.unlink(missing_ok=True)
                plan_with_rejection = replace(native_plan, suites=(first, replace(later, measurement=replace(later.measurement, current=rejected))))
                with pytest.raises(ValueError, match=diagnostic):
                    measure_pair(self.root, plan_with_rejection, PAIR, progress=self.quiet)
                assert b"shared gate new" in self.log.read_bytes()
                assert b" measure " not in self.log.read_bytes()

    def test_retained_preparation_rechecks_scope_and_preserves_pair_resume(self, native_plan, subtests):
        for change, diagnostic in (("artifact", "prepared executable changed"), ("input", "captured inputs changed"), ("flags", "environment changed")):
            with subtests.test(change=change), temporary_mapping(os.environ, {}):
                self.log.unlink(missing_ok=True)
                exports = []

                def tamper(event):
                    if event["event"] != "budget":
                        return
                    baseline = next(path for path in exports if path.name == "shared-baseline")
                    match change:
                        case "artifact":
                            (baseline / native_plan.suites[0].measurement.baseline.command[0]).write_bytes(b"replacement")
                        case "input":
                            (baseline / "input-shared.json").write_bytes(b"[0, 1]\r\n")
                        case "flags":
                            key = "CARGO_ENCODED_RUSTFLAGS"
                            os.environ[key] = "-Copt-level=2" if os.environ.get(key) == "-Copt-level=3" else "-Copt-level=3"

                with observe_exports(exports.append), pytest.raises(ValueError, match=diagnostic):
                    measure_pair(self.root, native_plan, PAIR, progress=ProgressReporter(mode="none", observer=tamper))
                assert b" measure " not in self.log.read_bytes()

        self.log.unlink()
        checkpoint = self.root / "prepared-resume"

        def interrupt(command, args=(), **kwargs):
            if args[:2] == ("later", "measure") and kwargs["cwd"].name == "later-current":
                raise KeyboardInterrupt()
            return run_command_live(command, args, **kwargs)

        with substitute("research_repo_tools.common_measurement.run_command_live", interrupt), pytest.raises(KeyboardInterrupt):
            measure_pair(self.root, native_plan, PAIR, checkpoint=checkpoint, progress=self.quiet)
        recorded = (checkpoint / "events.jsonl").read_bytes()
        completed = next(event["unit"] for line in recorded.splitlines() if (event := json.loads(line)["event"])["kind"] == "suite-complete")
        evidence = measure_pair(self.root, native_plan, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        assert (checkpoint / "events.jsonl").read_bytes().startswith(recorded)
        assert parse_suite_run(select_trial(evidence, 1)).units[0] == completed
        samples = [line for line in self.log.read_text().splitlines() if " measure " in line]
        assert samples == ["shared measure old", "shared measure new", "later measure old", "later measure old", "later measure new"]

    def reuse_fixture(self, *, mode="common", working_tree=False):
        selected = plan(self.log, mode=mode, owner="local")
        evidence = measure_pair(self.root, selected, PAIR, working_tree=working_tree, progress=self.quiet)
        # This fixture is the trusted acquisition owner. Snapshot its handoff
        # before any candidate corruption; production consumers cannot derive
        # their acceptance policy from an untrusted candidate archive.
        run = parse_suite_run(evidence)
        policy = ReusePolicy(
            ReleaseTarget("example/library", "v1.1.0", 7, "b" * 40),
            "local",
            run_identity(evidence),
            selected,
            tuple((suite, phase, source) for suite, phase, _, source in run.observations),
        )
        self.write_reuse(evidence, policy)
        return evidence, policy

    def dependency_plan(self, *, names=("shared", "later"), mode="independent"):
        selected = plan(self.log, names=names, mode=mode)
        suites = []
        for index, suite in enumerate(selected.suites):
            lock = f"{suite.name}.lock"
            for phase, files in enumerate(self.revisions.values()):
                files[lock] = f'[[package]]\nname="demo"\nversion="{index + 1}.{phase}.0"\n'.encode()
            measurement = suite.measurement.measurement
            suites.append(
                replace(
                    suite,
                    measurement=replace(
                        suite.measurement,
                        measurement=replace(
                            measurement,
                            harness=(*measurement.harness, lock),
                            dependencies=(("demo", lock),),
                            compatible=tuple(sorted((*measurement.compatible, "context.dependency.demo"))),
                        ),
                    ),
                )
            )
        return replace(selected, suites=tuple(suites))

    def test_profile_records_local_cargo_packages_without_exporting_or_measuring(self, capsys):
        measurement = plan(self.log, ("shared",)).document()["suites"][0]["measurement"]
        measurement["dependency-records"] = {"criterion": "Cargo.lock"}
        for name, content in self.revisions[PAIR.current].items():
            (self.root / name).write_bytes(content)
        package = {"name": "criterion", "version": "0.8.2", "checksum": "a" * 64}
        lock = self.root / "Cargo.lock"
        original = tomli_w.dumps({"package": [package]}).encode()
        lock.write_bytes(original)
        (self.root / "measurement.toml").write_bytes(tomli_w.dumps(measurement).encode())
        (self.root / "profile.toml").write_bytes(b'schema=1\nmeasurement="measurement.toml"\nrelease="v1.1.0"\n[probes]\n')
        args = ["--root", str(self.root), "performance", "profile", "profile.toml", "--output"]
        with substitute("research_repo_tools.measurement.resolve_revision", returns("b" * 40)):
            assert main([*args, "profile.json"]) == 0, capsys.readouterr().err
            assert main([*args, "Cargo.lock"]) == 1
        context = json.loads((self.root / "profile.json").read_bytes())["source"]["context"]
        assert context["dependency.criterion"] == package["version"]
        assert context["dependency-record.criterion"] == hashlib.sha256(deterministic_json(package)).hexdigest()
        assert "source-export" not in context and not self.log.exists()
        assert lock.read_bytes() == original
        lock.write_bytes(b'[package]\nname="criterion"\n')
        assert main([*args, "invalid.json"]) == 1
        assert "requires a Cargo package array" in capsys.readouterr().err
        assert not (self.root / "invalid.json").exists()

    def test_profile_protects_lockfiles_declared_only_by_a_later_suite(self, capsys):
        declaration = plan(self.log, ("shared", "later")).document()
        later = declaration["suites"][1]["measurement"]
        later["dependencies"] = {"peer": "peer.lock"}
        later["dependency-records"] = {"criterion": "criterion.lock"}
        for name, content in self.revisions[PAIR.current].items():
            (self.root / name).write_bytes(content)
        (self.root / "measurement.toml").write_bytes(tomli_w.dumps(declaration).encode())
        (self.root / "profile.toml").write_bytes(b'schema=1\nmeasurement="measurement.toml"\nrelease="v1.1.0"\n[probes]\n')
        args = ["--root", str(self.root), "performance", "profile", "profile.toml", "--output"]
        for package in ("criterion", "peer"):
            (self.root / f"{package}.lock").write_bytes(f'[[package]]\nname="{package}"\nversion="1.0.0"\n'.encode())
        with substitute("research_repo_tools.measurement.resolve_revision", returns("b" * 40)):
            assert main([*args, "profile.json"]) == 0, capsys.readouterr().err
            for name in ("criterion.lock", "peer.lock"):
                before = (self.root / name).read_bytes()
                assert main([*args, name]) == 1
                assert "duplicate target paths" in capsys.readouterr().err
                assert (self.root / name).read_bytes() == before

    def test_cargo_record_declarations_require_unique_packages_and_a_common_export(self):
        declaration = json.loads(deterministic_json(plan(self.log, ("shared",)).document()))
        measurement = declaration["suites"][0]["measurement"]
        measurement["dependency-records"] = {"criterion": "Cargo.lock"}
        measurement["dependencies"] = {"criterion": "other.lock"}
        with pytest.raises(ValueError, match="unique names"):
            parse_suite_plan(declaration)
        del measurement["dependencies"]
        measurement["harness-mode"] = "independent"
        with pytest.raises(ValueError, match="common exported harness"):
            parse_suite_plan(declaration)

    @pytest.mark.parametrize("change", ["checksum", "source", "dependencies", "missing", "ambiguous", "matching", "overlay", "overlay-match", "overlay-absent"])
    def test_cargo_records_compare_exported_packages_before_timing(self, change, capsys):
        declaration = plan(self.log, ("shared",), sources=(*SUITE_SOURCES, "Cargo.lock")).document()
        measurement = declaration["suites"][0]["measurement"]
        measurement["dependency-records"] = {"criterion": "Cargo.lock"}
        if change.startswith("overlay"):
            measurement["harness"] = [*measurement["harness"], "Cargo.lock"]
        if change == "overlay-absent":
            # Only the common harness supplies the file. The baseline never exported it.
            measurement["sources"] = SUITE_SOURCES
        (self.root / "measurement.toml").write_bytes(tomli_w.dumps(declaration).encode())
        record = {"name": "criterion", "version": "0.8.2", "source": "registry+https://private.example", "checksum": "a" * 64, "dependencies": ["a"]}
        baseline = dict(reversed(list(record.items())))
        if change in ("checksum", "overlay"):
            baseline["checksum"] = "b" * 64
        elif change == "source":
            baseline["source"] = "registry+https://other.example"
        elif change == "dependencies":
            baseline["dependencies"] = ["a", "b"]
        packages = [] if change == "missing" else [baseline]
        if change == "ambiguous":
            packages.append({**record, "version": "0.8.1"})
        if change != "overlay-absent":
            self.revisions[PAIR.baseline]["Cargo.lock"] = tomli_w.dumps({"package": [*packages, {"name": "extra", "version": "1"}]}).encode()
        self.revisions[PAIR.current]["Cargo.lock"] = b"# layout\r\n" + tomli_w.dumps({"package": [record]}).encode()
        (self.root / "Cargo.toml").write_bytes(self.revisions[PAIR.current]["Cargo.toml"])
        args = ["--root", str(self.root), "performance", "measure", "measurement.toml", PAIR.current, PAIR.baseline]
        status = main([*args, "--payload", "run.json", "--manifest", "evidence.json", "--progress", "none"])
        error = capsys.readouterr().err
        assert "private.example" not in error
        if change not in {"matching", "overlay-match"}:
            assert status == 1
            expected = {"missing": "missing", "ambiguous": "ambiguous", "overlay-absent": "missing exported lockfile"}
            assert expected.get(change, "differs") in error
            assert "criterion" in error
            assert not self.log.exists() or b" measure " not in self.log.read_bytes()
            assert not (self.root / "run.json").exists()
            return
        assert status == 0, error
        evidence = parse_evidence((self.root / "run.json").read_bytes(), (self.root / "evidence.json").read_bytes())
        assert b"private.example" not in evidence.payload
        run = parse_suite_run(evidence)
        assert run.plan.document()["suites"][0]["measurement"]["dependency-records"] == {"criterion": "Cargo.lock"}
        for _, _, _, source in run.observations:
            context = dict(source.context)
            assert context["dependency.criterion"] == "0.8.2"
            assert context["dependency-record.criterion"] == hashlib.sha256(deterministic_json(record)).hexdigest()
        # The independent policy must still require the record on replay.
        del measurement["dependency-records"]
        (self.root / "measurement.toml").write_bytes(tomli_w.dumps(declaration).encode())
        with pytest.raises(ValueError, match="declaration"):
            validate_run_policy(evidence, load_measurement(self.root, "measurement.toml"))
        damaged = json.loads(evidence.payload)
        context = damaged["units"][0]["observations"]["current"]["source"]["context"]
        context["dependency-record.criterion"] = "invalid"
        with pytest.raises(ValueError, match="package record"):
            parse_suite_run(replace(evidence, payload=deterministic_json(damaged)))
        del context["dependency-record.criterion"]
        with pytest.raises(ValueError, match="package records differ"):
            parse_suite_run(replace(evidence, payload=deterministic_json(damaged)))

    def test_report_checks_select_only_indexed_historical_declarations(self, capsys):
        (self.root / "Cargo.toml").write_bytes(self.revisions[PAIR.current]["Cargo.toml"])
        declaration = plan(self.log, ("shared",)).document()
        declaration.update(schema=6, schedule={"order": "sequential", "trials": 1})
        original = tomli_w.dumps(declaration).encode()
        active = self.root / "active.toml"
        frozen = self.root / "frozen.toml"
        active.write_bytes(original)
        frozen.write_bytes(original)
        report = self.root / "report.toml"
        config = b'schema=2\ncurrent="current.md"\narchive="history"\ntitle="Fixture"\nmeasurement="active.toml"\nrelease=true\n'
        report.write_bytes(config)
        args = ["--root", str(self.root), "performance"]
        paths = ["--payload", "run.json", "--manifest", "evidence.json"]
        acquire = [*args, "measure", "active.toml", PAIR.current, PAIR.baseline, *paths, "--progress", "none"]
        promote = [*args, "promote", "report.toml"]
        check = [*promote, "--check"]
        unmapped = f'[retained-measurements]\n"{"0" * 64}" = "frozen.toml"\n'.encode()
        report.write_bytes(config.split(b"measurement=")[0] + unmapped)
        assert main(check) == 1
        assert "requires an active measurement" in capsys.readouterr().err
        report.write_bytes(config + unmapped + b"[initialization]\nallow-empty=true\ndirectories=[]\nguards=[]\n")
        assert main(check) == 1
        assert "require indexed runs" in capsys.readouterr().err
        report.write_bytes(config)
        assert main(acquire) == 0
        for invalid, error in (
            (config.replace(b'measurement="active.toml"\n', b""), "requires an independent measurement policy"),
            (config.replace(b"release=true", b'release="true"'), "release must be a boolean"),
        ):
            report.write_bytes(invalid)
            before = snapshot(self.root)
            assert main([*promote, *paths]) == 1
            assert error in capsys.readouterr().err
            assert snapshot(self.root) == before
        report.write_bytes(config)
        assert main([*promote, *paths]) == 0
        history = self.root / "history"
        identity = json.loads((history / "latest.json").read_bytes())["run"]["id"]
        prior = history / "runs" / identity
        archived = {file: file.read_bytes() for file in prior.iterdir()}
        declaration["suites"][0]["measurement"]["probes"]["python"] = [sys.executable, "-V"]
        active.write_bytes(tomli_w.dumps(declaration).encode())
        assert main(check) == 1
        assert "scheduled acquisition declaration changed" in capsys.readouterr().err
        mapping = f'[retained-measurements]\n"{identity}" = "frozen.toml"\n'.encode()
        report.write_bytes(config + mapping)
        with substitute("research_repo_tools.measurement.capture_host", raises(AssertionError("offline"))):
            assert main(check) == 0
            read = Path.read_bytes

            def change_report(path):
                data = read(path)
                if path == report and data == config + mapping:
                    report.write_bytes(config + mapping + b"# changed during planning\n")
                return data

            with attribute(Path, "read_bytes", change_report):
                assert main(check) == 1
                assert "validated input changed" in capsys.readouterr().err
            report.write_bytes(config + mapping)
            planned = load_run_report_plan(self.root, "report.toml")
            assert main([*promote, *paths]) == 1
            assert "scheduled acquisition declaration changed" in capsys.readouterr().err
            frozen.write_bytes(active.read_bytes())
            with pytest.raises(ValueError, match="changed after planning"):
                publish_publication(planned)
            assert main(check) == 1
            assert "scheduled acquisition declaration changed" in capsys.readouterr().err
            frozen.write_bytes(original)
            for invalid in (mapping.replace(identity.encode(), b"0" * 64), mapping + mapping, mapping.replace(b"frozen", b"missing")):
                report.write_bytes(config + invalid)
                assert main(check) == 1
            report.write_bytes(config + mapping)
            retained = prior / "run.json"
            retained.write_bytes(archived[retained] + b" ")
            assert main(check) == 1
            retained.write_bytes(archived[retained])
        assert main(acquire) == 0
        successor = run_identity(parse_evidence((self.root / "run.json").read_bytes(), (self.root / "evidence.json").read_bytes()))
        assert successor != identity
        report.write_bytes(config + mapping + f'"{successor}" = "frozen.toml"\n'.encode())
        assert main([*promote, *paths]) == 1
        assert "does not identify an indexed run" in capsys.readouterr().err
        report.write_bytes(config + mapping)
        assert main([*promote, *paths]) == 0
        assert main(check) == 0
        assert json.loads((history / "latest.json").read_bytes())["run"]["id"] == successor
        # A bad selected mapping cannot fall back to a matching active policy.
        report.write_bytes(config + mapping + f'"{successor}" = "frozen.toml"\n'.encode())
        assert main(check) == 1
        assert "scheduled acquisition declaration changed" in capsys.readouterr().err
        report.write_bytes(config + mapping)
        assert {file: file.read_bytes() for file in prior.iterdir()} == archived
        retained.write_bytes(archived[retained] + b" ")
        assert main(check) == 1

    def test_dependency_labels_use_owning_suite_and_originating_phase(self, subtests):
        selected = self.dependency_plan()
        evidence = measure_pair(self.root, selected, PAIR, progress=self.quiet)
        run = parse_suite_run(evidence)
        assert {(suite, phase): dict(source.context)["dependency.demo"] for suite, phase, _, source in run.observations} == {
            ("shared", "baseline"): "1.0.0",
            ("shared", "current"): "1.1.0",
            ("later", "baseline"): "2.0.0",
            ("later", "current"): "2.1.0",
        }
        assert all("dependency.demo" not in dict(source.context) for _, source in evidence.sources)
        payload, manifest = write_run(self.root, evidence)
        config = (
            'schema=2\npayload="run.json"\nmanifest="evidence.json"\n'
            'unit="ns"\nstatistic="median"\ncsv="result.csv"\n'
            'rows=[{key="case",label="Case",coordinate=1}]\n'
            'plot={path="result.svg",title="Timings",x-label="Case",y-label="ns"}\n'
            "series=["
            + ",".join(
                f'{{name="{suite}/{phase}",label="{suite} {phase}",label-version="dependency.demo",rows={{case="{suite}/case"}}}}'
                for suite in ("shared", "later")
                for phase in ("baseline", "current")
            )
            + "]\n"
            '[provenance.baseline]\nrelease="v1.0.0"\nrevision="' + "a" * 40 + '"\n'
            '[provenance.current]\nrelease="v1.1.0"\nrevision="' + "b" * 40 + '"\n'
        )
        (self.root / "publication.toml").write_text(config, encoding="utf-8", newline="\n")
        prepared = load_publication(self.root, "publication.toml", artifacts_only=True)
        assert not (self.root / "result.csv").exists()
        records = list(csv.DictReader(io.StringIO(dict(prepared.outputs)["result.csv"].decode())))
        assert [(row["phase"], row["version"]) for row in records] == [("baseline", "1.0.0"), ("current", "1.1.0"), ("baseline", "2.0.0"), ("current", "2.1.0")]
        assert all(row["source_kind"] == "version-only" and row["revision"] == row["source_sha256"] == "" for row in records)
        for content in dict(prepared.outputs).values():
            for label in (b"shared baseline 1.0.0", b"shared current 1.1.0", b"later baseline 2.0.0", b"later current 2.1.0"):
                assert label in content
        publish_publication(prepared)
        outputs = {name: (self.root / name).read_bytes() for name, _ in prepared.outputs}
        # Missing metadata and a row owned by another suite must not borrow a version.
        for invalid in (
            config.replace('label-version="dependency.demo"', 'label-version="dependency.absent"', 1),
            config.replace('rows={case="shared/case"}', 'rows={case="later/case"}', 1),
        ):
            (self.root / "publication.toml").write_text(invalid, encoding="utf-8", newline="\n")
            with pytest.raises(ValueError):
                load_publication(self.root, "publication.toml", artifacts_only=True)
            assert {name: (self.root / name).read_bytes() for name in outputs} == outputs
        assert ((self.root / "run.json").read_bytes(), (self.root / "evidence.json").read_bytes()) == (payload, manifest)
        (self.root / "publication.toml").write_text(config, encoding="utf-8", newline="\n")
        for key, value in (("release", "v9.0.0"), ("dependency.demo", "")):
            raw = json.loads(evidence.payload)
            raw["units"][0]["observations"]["baseline"]["source"]["context"][key] = value
            altered = replace(evidence, payload=deterministic_json(raw))
            write_run(self.root, altered)
            with subtests.test(key=key), pytest.raises(ValueError):
                load_publication(self.root, "publication.toml", artifacts_only=True)
            assert {name: (self.root / name).read_bytes() for name in outputs} == outputs

    def test_dependency_label_rejects_unavailable_owning_observation(self):
        selected = self.dependency_plan(names=("shared", "new"), mode="common")
        evidence = measure_pair(self.root, selected, PAIR, progress=self.quiet)
        write_run(self.root, evidence)
        (self.root / "result.csv").write_bytes(b"prior output\r\n")
        config = (
            'schema=2\npayload="run.json"\nmanifest="evidence.json"\n'
            'unit="ns"\nstatistic="median"\ncsv="result.csv"\nmissing="unavailable"\n'
            'rows=[{key="case",label="Case"}]\n'
            'series=[{name="new/baseline",label="New",label-version="dependency.demo",rows={case="new/case"}}]\n'
            '[provenance.baseline]\nrelease="v1.0.0"\nrevision="' + "a" * 40 + '"\n'
            '[provenance.current]\nrelease="v1.1.0"\nrevision="' + "b" * 40 + '"\n'
        )
        (self.root / "publication.toml").write_text(config, encoding="utf-8", newline="\n")
        with pytest.raises(ValueError, match="one owning suite observation: new/baseline"):
            load_publication(self.root, "publication.toml", artifacts_only=True)
        assert (self.root / "result.csv").read_bytes() == b"prior output\r\n"

    def write_reuse(self, evidence, policy):
        write_run(self.root, evidence)
        (self.root / "reuse-policy.json").write_bytes(serialize_reuse_policy(policy))

    def reuse_plan(self, **kwargs):
        return plan_reuse_archive(self.root, "run.json", "evidence.json", "reuse-policy.json", "archive.tar.gz", **kwargs)

    def test_reuse_renders_and_packages_one_acquisition_with_exact_provenance(self) -> None:
        evidence, policy = self.reuse_fixture()
        # Preserve a valid noncanonical envelope, including CRLF and whitespace.
        payload, manifest = serialize_evidence(evidence)
        manifest = b" \r\n" + manifest.replace(b"\n", b"\r\n")
        evidence = parse_evidence(payload, manifest)
        policy = replace(policy, identity=run_identity(evidence), comparisons=((("baseline", "shared/case"), ("current", "shared/case")),))
        self.write_reuse(evidence, policy)
        before = self.log.read_bytes()
        with (
            substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("no native rerun"))),
            substitute("research_repo_tools.measurement.capture_host", raises(AssertionError("no host recapture"))),
            substitute("research_repo_tools.source_exports.capture_source", raises(AssertionError("no source recapture"))),
        ):
            candidate = self.reuse_plan()
            assert not (self.root / "archive.tar.gz").exists()
            publish_publication(candidate)
            retained = verify_reuse_archive(self.root / "archive.tar.gz", parse_reuse_policy(serialize_reuse_policy(policy)))
            assert serialize_evidence(retained) == (payload, manifest)
            assert publish_publication(self.reuse_plan()) == ()
            report = render_run(retained)
            assert policy.identity.encode() in report
            assert report.startswith(b"<!-- research-repo-tools/run-report/v4 -->")
            assert max(map(len, report.decode().splitlines())) <= 160
            original = b"intro\r\n<!-- begin -->\r\nold\r\n<!-- end -->\r\nend\xff"
            (self.root / "README.md").write_bytes(original)
            readme = plan_publication(
                self.root,
                "README.md",
                MarkerPair("<!-- begin -->", "<!-- end -->"),
                report.decode(),
                inputs={"run.json": payload, "evidence.json": manifest},
            )
            publish_publication(readme)
            assert (self.root / "README.md").read_bytes().endswith(b"<!-- end -->\r\nend\xff")
        assert self.log.read_bytes() == before
        extract_archive(self.root / "archive.tar.gz", self.root / "extracted")
        receipt = json.loads((self.root / "extracted/reuse.json").read_bytes())
        assert receipt["target"]["commit"] == "b" * 40
        assert {item["suite"] for item in receipt["projection"]} == {"shared", "new"}
        for _, phase, sample, _ in parse_suite_run(evidence).observations:
            if phase == "current":
                for case in sample.cases:
                    for name, content in (
                        ("benchmark.json", case.benchmark),
                        ("estimates.json", case.estimates),
                        ("sample.json", case.sample),
                        *case.raw_files,
                    ):
                        assert (self.root / f"extracted/criterion/{case.storage_path}/new/{name}").read_bytes() == content
        assert not (self.root / "extracted/criterion/shared/v1.1.0").exists()

    def test_reuse_rejects_independent_assertion_drift_and_malformed_evidence(self, subtests) -> None:
        evidence, policy = self.reuse_fixture()
        first = policy.observations[0]
        context = dict(first[2].context)
        changed_plan = replace(policy.measurement.suites[0], contract="another-contract")
        for change in (
            replace(policy, identity="0" * 64),
            replace(policy, target=replace(policy.target, commit="c" * 40)),
            replace(policy, target=replace(policy.target, tag="v1.2.0")),
            replace(policy, target=replace(policy.target, repository="other/library")),
            replace(policy, acquisition_owner="github-actions"),
            replace(policy, observations=policy.observations[1:]),
            replace(policy, observations=((first[0], first[1], replace(first[2], source_sha256="0" * 64)), *policy.observations[1:])),
            replace(
                policy,
                observations=((first[0], first[1], replace(first[2], context=tuple({**context, "tool.python": '"other"'}.items()))), *policy.observations[1:]),
            ),
            replace(policy, measurement=SuiteMeasurementPlan((changed_plan, *policy.measurement.suites[1:]))),
        ):
            self.write_reuse(evidence, change)
            with subtests.test(change=change), pytest.raises(ValueError):
                self.reuse_plan()
            assert not (self.root / "archive.tar.gz").exists()
        for field, value in (("cases", []), ("policy", {})):
            raw = json.loads(evidence.payload)
            raw["units"][0]["observations"]["current"]["sample"][field] = value
            self.write_reuse(replace(evidence, payload=deterministic_json(raw)), policy)
            with pytest.raises(ValueError):
                self.reuse_plan()
        for key, value in (("gate-status", "failed"), ("repository", "other/library")):
            raw = json.loads(evidence.payload)
            raw["units"][0]["observations"]["current"]["source"]["context"][key] = value
            self.write_reuse(replace(evidence, payload=deterministic_json(raw)), policy)
            with pytest.raises(ValueError):
                self.reuse_plan()
        self.write_reuse(replace(evidence, payload_schema="research-repo-tools/complete-run/v3"), policy)
        with pytest.raises(ValueError, match="v4"):
            self.reuse_plan()

    def test_reuse_revalidates_inputs_outputs_limits_and_rolls_back(self, subtests) -> None:
        evidence, policy = self.reuse_fixture()
        for name in ("run.json", "evidence.json", "reuse-policy.json", "archive.tar.gz"):
            candidate = self.reuse_plan()
            path = self.root / name
            before = path.read_bytes() if path.exists() else None
            path.write_bytes(b"concurrent replacement")
            with subtests.test(name=name), pytest.raises(ValueError, match="changed"):
                publish_publication(candidate)
            assert path.read_bytes() == b"concurrent replacement"
            if before is None:
                path.unlink()
            else:
                path.write_bytes(before)
        with substitute("research_repo_tools.files._replace_path", raises(OSError("interrupted"))), pytest.raises(OSError):
            publish_publication(self.reuse_plan())
        assert not (self.root / "archive.tar.gz").exists()
        for output in ("run.json", "RUN.JSON", "run.json/nested", "../escaped.tar.gz"):
            with subtests.test(output=output), pytest.raises(ValueError):
                plan_reuse_archive(self.root, "run.json", "evidence.json", "reuse-policy.json", output)
        for limits in (ArchiveLimits(members=2), ArchiveLimits(content_bytes=20), ArchiveLimits(archive_bytes=20)):
            with subtests.test(limits=limits), pytest.raises(ValueError):
                self.reuse_plan(limits=limits)
        (self.root / "archive.tar.gz").write_bytes(b"previous immutable archive")
        with pytest.raises(ValueError, match="immutable output differs"):
            self.reuse_plan()
        assert (self.root / "archive.tar.gz").read_bytes() == b"previous immutable archive"
        assert (self.root / "run.json").read_bytes() == evidence.payload
        assert serialize_reuse_policy(parse_reuse_policy((self.root / "reuse-policy.json").read_bytes())) == serialize_reuse_policy(policy)

    def test_reuse_verifier_rejects_tampering_extra_members_and_unsafe_paths(self, subtests) -> None:
        _, policy = self.reuse_fixture()
        publish_publication(self.reuse_plan())
        archive = self.root / "archive.tar.gz"
        with tarfile.open(archive) as source:
            files = {}
            for member in source.getmembers():
                stream = source.extractfile(member)
                assert stream is not None
                files[member.name] = stream.read()
        for name, content in (
            ("reuse.json", b"{}"),
            ("criterion/shared/new/sample.json", b"{}"),
            ("extra", b"extra"),
            ("../escape", b"unsafe"),
            ("EVIDENCE/extra", b"alias"),
        ):
            changed = {**files, name: content}
            candidate = self.root / "changed.tar.gz"
            with tarfile.open(candidate, "w:gz") as output:
                for path, data in changed.items():
                    member = tarfile.TarInfo(path)
                    member.size = len(data)
                    output.addfile(member, io.BytesIO(data))
            with tarfile.open(candidate) as source:
                assert name in source.getnames()
            with subtests.test(name=name), pytest.raises(ValueError):
                verify_reuse_archive(candidate, policy)
        with pytest.raises(ValueError):
            verify_reuse_archive(archive, replace(policy, identity="0" * 64))

    def test_reuse_preserves_absolute_cross_host_results_but_rejects_requested_ratios(self, subtests) -> None:
        evidence, policy = self.reuse_fixture(mode="independent")
        raw = json.loads(evidence.payload)
        for unit in raw["units"]:
            if "current" in unit["observations"]:
                context = unit["observations"]["current"]["source"]["context"]
                host = json.loads(context["host"])
                host["cpu"] = "different collection host"
                context["host"] = json.dumps(host)
        evidence = replace(evidence, payload=deterministic_json(raw))
        policy = replace(
            policy, identity=run_identity(evidence), observations=tuple((s, p, source) for s, p, _, source in parse_suite_run(evidence).observations)
        )
        self.write_reuse(evidence, policy)
        publish_publication(self.reuse_plan())
        assert serialize_evidence(verify_reuse_archive(self.root / "archive.tar.gz", policy)) == serialize_evidence(evidence)
        for pair in ((("baseline", "shared/case"), ("current", "shared/case")), (("current", "new/case"), ("current", "shared/case"))):
            with subtests.test(pair=pair), pytest.raises(ValueError, match="ineligible"):
                verify_reuse_archive(self.root / "archive.tar.gz", replace(policy, comparisons=(pair,)))

    def test_reuse_rejects_prospective_source_even_with_matching_release_label(self) -> None:
        original = self.revisions["v1.1.0"]
        for name, data in original.items():
            (self.root / name).write_bytes(data)
        (self.root / "revision").write_bytes(b"prospective")
        with substitute("research_repo_tools.source_exports.select_files", returns(tuple(sorted(original)))):
            self.reuse_fixture(working_tree=True)
        with pytest.raises(ValueError, match="working-tree"):
            self.reuse_plan()
        assert not (self.root / "archive.tar.gz").exists()

    def test_reuse_rejects_cross_suite_storage_aliases(self, subtests) -> None:
        evidence, policy = self.reuse_fixture()
        for storage in ("shared", "SHARED"):
            raw = json.loads(evidence.payload)
            raw["units"][1]["observations"]["current"]["sample"]["cases"][0]["storage_path"] = storage
            changed = replace(evidence, payload=deterministic_json(raw))
            self.write_reuse(changed, replace(policy, identity=run_identity(changed)))
            with subtests.test(storage=storage), pytest.raises(ValueError):
                self.reuse_plan()
            assert not (self.root / "archive.tar.gz").exists()

    def test_union_ratios_removed_and_advanced_baseline(self, subtests) -> None:
        for mode in ("common", "independent"):
            with subtests.test(mode=mode):
                selected = plan(self.log, mode=mode)
                evidence = measure_pair(self.root, selected, PAIR, progress=self.quiet)
                run = parse_suite_run(parse_evidence(*serialize_evidence(evidence)))
                assert dict(run.phases)["baseline"].policy.expected == ("removed/case", "shared/case")
                assert dict(run.phases)["current"].policy.expected == ("new/case", "shared/case")
                assert comparison_incompatibilities(evidence, ("baseline", "shared/case"), ("current", "shared/case")) == ()
                validate_run_policy(evidence, selected, release=True)
                for _, _, sample, _ in run.observations:
                    assert dict(sample.cases[0].raw_files)["tukey.json"] == b"[1, 2, 3, 4]\r\n"
                report = render_run(evidence)
                assert b"outside declared release interval" in report
                assert b"one-sided workload" in report
        calls = self.log.read_text().splitlines()
        assert not any(line.startswith("new ") and line.endswith(" old") for line in calls)
        assert not any(line.startswith("removed ") and line.endswith(" new") for line in calls)
        revisions = {"v1.1.0": sources(("new",), "old"), "v1.2.0": sources(("new",), "new")}
        with substitute("research_repo_tools.source_exports._git", git_model(revisions)):
            evidence = measure_pair(self.root, plan(self.log, ("new",)), ReleasePair("v1.2.0", "v1.1.0"), progress=self.quiet)
        assert len(parse_suite_run(evidence).observations) == 2

    def test_supported_compile_and_missing_case_fail_instead_of_becoming_unavailable(self) -> None:
        selected = plan(self.log, ("new",))
        revisions = {"v1.1.0": sources((), "old"), "v1.2.0": sources(("new",), "new")}
        with substitute("research_repo_tools.source_exports._git", git_model(revisions)), pytest.raises(subprocess.CalledProcessError):
            measure_pair(self.root, selected, ReleasePair("v1.2.0", "v1.1.0"), progress=self.quiet)
        first = selected.suites[0]
        policy = first.measurement.current.policy
        assert isinstance(policy, DiscoveryPolicy)
        changed = replace(policy, discovery=replace(policy.discovery, required=("new/missing",)))
        invalid = SuiteMeasurementPlan((replace(first, measurement=replace(first.measurement, current=replace(first.measurement.current, policy=changed))),))
        with pytest.raises(ValueError, match="required"):
            measure_pair(self.root, invalid, PAIR, progress=self.quiet)

    def test_exports_follow_required_phases_and_release_completed_suites(self, subtests) -> None:
        for mode in ("common", "independent"):
            with subtests.test(mode=mode):
                exports = {}

                def observe_export(destination):
                    suite = destination.name.rsplit("-", 1)[0]
                    assert all(not path.exists() for name, path in exports.items() if name.rsplit("-", 1)[0] != suite)
                    exports[destination.name] = destination

                def checked_command(command, args=(), **kwargs):
                    if args[1:3] == ("new", "measure"):
                        assert not exports["shared-baseline"].exists()
                        assert not exports["shared-current"].exists()
                    return run_command_live(command, args, **kwargs)

                with (
                    observe_exports(observe_export),
                    substitute("research_repo_tools.common_measurement.run_command_live", checked_command),
                ):
                    evidence = measure_pair(self.root, plan(self.log, mode=mode), PAIR, progress=self.quiet)
                expected = {"shared-baseline", "shared-current", "new-current", "removed-baseline"}
                if mode == "common":
                    expected.add("removed-current")  # Supplies the current harness, never measured.
                assert set(exports) == expected
                assert all(not path.exists() for path in exports.values())
                assert len(parse_suite_run(evidence).observations) == 4

    def test_late_gate_failure_precedes_all_timing_and_releases_exports(self) -> None:
        selected = plan(self.log, ("shared", "later"))
        first, later = selected.suites
        failing = replace(later.measurement.current, gate=(sys.executable, COMMAND, "exit", "1"))
        selected = SuiteMeasurementPlan((first, replace(later, measurement=replace(later.measurement, current=failing))))
        exports = []

        class ConsumerReporter(ProgressReporter):
            def __bool__(self) -> bool:
                return False

        events = []
        with observe_exports(exports.append), pytest.raises(ValueError, match="gate failed"):
            measure_pair(self.root, selected, PAIR, progress=ConsumerReporter(mode="none", observer=events.append))
        rejected = [event for event in events if event["suite"] == "later" and event["phase"] == "current" and event["state"] == "gate"]
        assert [event["event"] for event in rejected] == ["started", "failed"]
        assert events[-1] == rejected[-1]
        assert all(event["completed"] == 0 and event["remaining"] is None for event in events)
        assert "shared gate new" in self.log.read_text()
        assert " measure " not in self.log.read_text()
        assert all(not path.exists() for path in exports)

    def test_gate_interruption_preserves_discovered_budget_and_empty_checkpoint(self, subtests) -> None:
        selected = plan(self.log, ("shared",))
        for phase in ("baseline", "current"):
            with subtests.test(phase=phase):
                self.log.write_bytes(b"")
                events = []
                reporter = ProgressReporter(mode="none", observer=events.append)
                checkpoint = self.root / f"checkpoint-{phase}"
                interruption = KeyboardInterrupt("gate interrupted")

                def interrupt(command, args=(), **kwargs):
                    result = run_command_live(command, args, **kwargs)
                    # The second preparation has a discovered budget but has
                    # not accepted a sample or checkpoint unit yet.
                    if "gate" in args and reporter.total is not None and reporter.phase == phase:
                        raise interruption
                    return result

                with substitute("research_repo_tools.common_measurement.run_command_live", interrupt), pytest.raises(KeyboardInterrupt) as caught:
                    measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, progress=reporter)
                assert caught.value is interruption
                last = events[-1]
                assert (last["event"], last["state"], last["suite"], last["phase"]) == ("interrupted", "gate", "shared", phase)
                assert (last["completed"], last["remaining"], last["total"]) == (0, 2, 2)
                assert [item["remaining"] for item in last["inventory"]] == [1, 1]
                rejected = [
                    event["event"]
                    for event in events
                    if event["state"] == "gate" and event["phase"] == phase and event["total"] is not None and event["event"] != "budget"
                ]
                assert rejected == ["started", "interrupted"]
                assert " measure " not in self.log.read_text()
                assert list(checkpoint.glob("unit-*.json")) == []
                assert not (checkpoint / ".writer").exists()

    @pytest.mark.parametrize("kind", ["pair", "suite"])
    @pytest.mark.parametrize("phase", ["baseline", "current"])
    def test_cli_rejected_gates_preserve_native_diagnostics_and_existing_evidence(self, kind, phase, capfdbinary) -> None:
        original = {"run.json": b"retained payload\r\n", "evidence.json": b"retained manifest\r\n"}
        for name, data in (self.revisions[PAIR.current] | original).items():
            (self.root / name).write_bytes(data)
        suite = plan(self.log, ("shared",)).document()
        measurement = suite["suites"][0]["measurement"]
        measurement["phases"][phase]["gate"] = [sys.executable, COMMAND, "bytes", b"gate stdout\r\n\xff\n".hex(), b"gate stderr\r\n\xfe\n".hex(), "7"]
        (self.root / "measurement.toml").write_bytes(tomli_w.dumps(suite if kind == "suite" else measurement).encode())
        outputs = ["--payload", "run.json", "--manifest", "evidence.json", "--report", "report.md", "--progress", "json"]
        # Capture the gate child's inherited descriptors, including non-UTF-8 bytes.
        status = main(["--root", str(self.root), "performance", "measure", "measurement.toml", PAIR.current, PAIR.baseline, *outputs])
        stdout, stderr = capfdbinary.readouterr()
        assert status == 1, stderr
        assert stdout == b"gate stdout\r\n\xff\n", stderr
        assert b"gate stderr\r\n\xfe\n" in stderr
        assert f"{phase} preflight gate failed".encode() in stderr
        events = [json.loads(line) for line in stderr.splitlines() if line.startswith(b"{")]
        last = events[-1]
        assert (last["event"], last["state"], last["suite"], last["phase"]) == ("failed", "gate", "shared" if kind == "suite" else None, phase)
        rejected = [event["event"] for event in events if event["state"] == "gate" and event["phase"] == phase]
        assert rejected == ["started", "failed"]
        assert all(event["completed"] == 0 and event["remaining"] is None for event in events)
        assert not any(event["state"] in {"acquisition", "retention"} for event in events)
        assert " measure " not in self.log.read_text()
        for name, data in original.items():
            assert (self.root / name).read_bytes() == data
        assert not (self.root / "report.md").exists()

    def test_recreated_exports_reject_changed_host_or_discovery_before_timing(self, subtests) -> None:
        for changed in ("host", "discovery"):
            with subtests.test(changed=changed):
                self.log.write_bytes(b"")
                exports = []
                preparations = 0

                def observe_export(destination):
                    nonlocal preparations
                    if destination.name == "shared-baseline":
                        preparations += 1
                    exports.append(destination)

                def host(*args, **kwargs):
                    return replace(HOST, cpu="changed") if changed == "host" and preparations > 1 else HOST

                def discovery(command, args=(), **kwargs):
                    result = run_command(command, args, **kwargs)
                    if changed == "discovery" and preparations > 1:
                        result.stdout += "shared/extra: benchmark\n"
                    return result

                with (
                    observe_exports(observe_export),
                    substitute("research_repo_tools.measurement.capture_host", host),
                    substitute("research_repo_tools.criterion_inventory.run_command", discovery),
                    pytest.raises(ValueError, match="preparation changed before measurement"),
                ):
                    measure_pair(self.root, plan(self.log, ("shared",)), PAIR, progress=self.quiet)
                assert " measure " not in self.log.read_text()
                assert all(not path.exists() for path in exports)

    def test_session_environment_changes_allow_resume_and_other_changes_reject(self, subtests) -> None:
        selected = plan(self.log, ("shared",))
        first = selected.suites[0]
        configured = replace(
            first.measurement,
            baseline=replace(first.measurement.baseline, environment=(("SSH_TTY", "/dev/declared-tty"),)),
            current=replace(first.measurement.current, environment=(("SSH_TTY", "/dev/declared-tty"),)),
        )
        selected = SuiteMeasurementPlan((replace(first, measurement=configured),))
        checkpoint = self.root / "checkpoint"
        ignored = (
            "_",
            "SHLVL",
            "TERM_SESSION_ID",
            "ITERM_SESSION_ID",
            "SSH_CONNECTION",
            "SSH_CLIENT",
            "SSH_TTY",
            "SSH_AUTH_SOCK",
            "SSH_AGENT_PID",
            "TMUX",
            "TMUX_PANE",
            "STY",
            "WINDOW",
            "WINDOWID",
        )

        def changing_session(command, args=(), **kwargs):
            for name in ignored:
                os.environ[name] += "-next"
            return run_command_live(command, args, **kwargs)

        with temporary_mapping(os.environ, dict.fromkeys(ignored, "first")):
            with substitute("research_repo_tools.common_measurement.run_command_live", changing_session):
                measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, progress=self.quiet)
            accepted = (checkpoint / "unit-shared.json").read_bytes()
            for name in ignored:
                os.environ[name] = "second"
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
            assert (checkpoint / "unit-shared.json").read_bytes() == accepted
            assert self.log.read_text().splitlines().count("shared measure old") == 1
            assert self.log.read_text().splitlines().count("shared measure new") == 1
            for name in ("RRT_UNKNOWN_SESSION_VALUE", "SSH_UNKNOWN_VALUE", "OMP_NUM_THREADS", "PATH", "TERM"):
                with subtests.test(name=name), temporary_mapping(os.environ, {name: "changed"}), pytest.raises(ValueError, match="environment-sha256"):
                    measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
            changed = SuiteMeasurementPlan((replace(first, measurement=replace(configured, current=replace(configured.current, environment=()))),))
            with pytest.raises(ValueError, match="declaration"):
                measure_pair(self.root, changed, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)

            def changing_input(command, args=(), **kwargs):
                os.environ["RRT_UNKNOWN_SESSION_VALUE"] = "changed"
                return run_command_live(command, args, **kwargs)

            with (
                substitute("research_repo_tools.common_measurement.run_command_live", changing_input),
                pytest.raises(ValueError, match="acquisition environment changed"),
            ):
                measure_pair(self.root, selected, PAIR, progress=self.quiet)

    def test_normalized_same_release_cannot_be_promoted(self) -> None:
        original = self.revisions["v1.1.0"]
        for name, data in original.items():
            (self.root / name).write_bytes(data)
        (self.root / "revision").write_bytes(b"working")
        selected = plan(self.log, ("shared",))
        with substitute("research_repo_tools.source_exports.select_files", returns(tuple(sorted(original)))):
            evidence = measure_pair(self.root, selected, ReleasePair("v1.1.0", "v1.1.0"), working_tree=True, progress=self.quiet)
        raw = json.loads(evidence.payload)
        raw["units"][0]["availability"]["current"]["release"] = "1.1.0"
        raw["units"][0]["observations"]["current"]["source"]["context"]["release"] = "1.1.0"
        changed = replace(
            evidence,
            payload=deterministic_json(raw),
            sources=tuple(
                (phase, replace(source, context=tuple({**dict(source.context), "release": "1.1.0"}.items())) if phase == "current" else source)
                for phase, source in evidence.sources
            ),
        )
        validate_run_policy(changed, selected)
        with pytest.raises(ValueError, match="same-release"):
            validate_run_policy(changed, selected, release=True)

    def test_document_publication_uses_current_phase_source_inventory(self, subtests) -> None:
        self.revisions["v1.0.0"]["baseline-only.json"] = b"historical compiler input\r\n"
        self.revisions["v1.1.0"]["current-input.json"] = b"current compiler input\r\n"
        selected = plan(
            self.log,
            ("shared",),
            sources=("unused-default-*.json",),
            phase_sources={"baseline": (*SUITE_SOURCES, "baseline-only.json"), "current": (*SUITE_SOURCES, "current-*.json")},
        )
        evidence = measure_pair(self.root, selected, PAIR, progress=self.quiet)
        measured = self.log.read_bytes()
        for name, data in self.revisions["v1.1.0"].items():
            (self.root / name).write_bytes(data)
        payload, manifest = write_run(self.root, evidence)
        document = self.root / "README.md"
        document.write_bytes(b"head\r\n<!-- BEGIN -->\r\nold\r\n<!-- END -->\r\ntail\r\n")
        (self.root / "releases.txt").write_bytes(b"current=v1.1.0\nprevious=v1.0.0\n")
        (self.root / "publication.toml").write_text(
            'schema=2\ndocument="README.md"\nbegin="<!-- BEGIN -->"\nend="<!-- END -->"\n'
            'payload="run.json"\nmanifest="evidence.json"\nunit="ns"\nstatistic="median"\n'
            'rows=[{key="case",label="Case"}]\n'
            'series=[{name="shared/current",label="Current",rows={case="shared/case"}}]\n'
            "references=["
            '{path="Cargo.toml",pattern=\'^version="(?P<value>[^"]+)"$\',source="version"},'
            '{path="releases.txt",pattern=\'^current=(?P<value>.*)$\',source="tag"},'
            '{path="releases.txt",pattern=\'^previous=(?P<value>.*)$\',source="previous-tag"}]\n'
            '[provenance.baseline]\nrelease="v1.0.0"\nrevision="' + "a" * 40 + '"\n'
            '[provenance.current]\nrelease="v1.1.0"\nrevision="' + "b" * 40 + '"\n',
            encoding="utf-8",
            newline="\n",
        )
        with substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("publication must not reacquire"))):
            prepared = load_publication(self.root, "publication.toml")
            current = self.root / "current-input.json"
            original = current.read_bytes()
            assert dict(prepared.originals)[current.name] == original
            assert "baseline-only.json" not in dict(prepared.originals)
            publish_publication(prepared)
            published = document.read_bytes()
            assert published.startswith(b"head\r\n")
            assert published.endswith(b"tail\r\n")
            assert b"Current" in published
            assert publish_publication(load_publication(self.root, "publication.toml")) == ()
            added = self.root / "current-added.json"
            for damage in ("changed", "deleted", "added"):
                current.write_bytes(original)
                added.unlink(missing_ok=True)
                prepared = load_publication(self.root, "publication.toml")
                if damage == "changed":
                    current.write_bytes(b"changed compiler input\r\n")
                elif damage == "deleted":
                    current.unlink()
                else:
                    added.write_bytes(b"new matching compiler input\r\n")
                with subtests.test(damage=damage):
                    with pytest.raises(ValueError, match="publication (input or output|source inventory) changed"):
                        publish_publication(prepared)
                    with pytest.raises(ValueError, match="source-inventory differs from measured inputs|source pattern has no matches"):
                        load_publication(self.root, "publication.toml")
                    assert document.read_bytes() == published
        assert self.log.read_bytes() == measured
        assert ((self.root / "run.json").read_bytes(), (self.root / "evidence.json").read_bytes()) == (payload, manifest)

    def test_prepare_artifacts_derive_suite_inventories(self, subtests) -> None:
        original = self.revisions["v1.1.0"]
        for name, data in original.items():
            (self.root / name).write_bytes(data)
        selected = plan(self.log, ("shared",))
        with substitute("research_repo_tools.source_exports.select_files", returns(tuple(sorted(original)))):
            evidence = measure_pair(self.root, selected, PAIR, working_tree=True, progress=self.quiet)
        payload, manifest = write_run(self.root, evidence)
        config = (
            'schema=2\npayload="run.json"\nmanifest="evidence.json"\n'
            'repository="example/project"\ntag-policy="prepare"\n'
            'unit="ns"\nstatistic="median"\ncsv="result.csv"\n'
            'rows=[{key="case",label="Case"}]\n'
            'series=[{name="shared/current",label="Current",rows={case="shared/case"}}]\n'
            '[provenance.baseline]\nrelease="v1.0.0"\nrevision="' + "a" * 40 + '"\n'
            '[provenance.current]\nrelease="v1.1.0"\nrevision="' + "b" * 40 + '"\n'
        )
        (self.root / "publication.toml").write_text(config, encoding="utf-8", newline="\n")
        tagged_files = None

        def publication_git(root, *args, **kwargs):
            assert root == self.root and tagged_files is not None
            return git_model({"v1.0.0": {}, "v1.1.0": tagged_files})(root, *args, **kwargs)

        self.stack.enter_context(substitute("research_repo_tools.publication._local_tag_exists", lambda root, tag: tagged_files is not None))
        self.stack.enter_context(substitute("research_repo_tools.git_inspect._local_git", publication_git))
        output_path = self.root / "result.csv"
        output_path.write_bytes(b"previous artifact\r\n")
        prepared = load_publication(self.root, "publication.toml", artifacts_only=True)
        assert prepared.glob_checks
        for name in ("revision", "apis.json", "bench.py", "input-shared.json"):
            assert dict(prepared.originals)[name] == original[name]
        expected_files = {
            **{name: original[name] for name in ("revision", "apis.json", "bench.py", "input-shared.json")},
            "run.json": payload,
            "evidence.json": manifest,
            "result.csv": dict(prepared.outputs)["result.csv"],
        }
        tagged_files = dict(expected_files)
        assert load_publication(self.root, "publication.toml", artifacts_only=True).outputs == prepared.outputs
        for name in ("revision", "run.json", "evidence.json", "result.csv"):
            tagged_files = {**expected_files, name: b"different tagged bytes\r\n"}
            with subtests.test(path=name):
                with pytest.raises(ValueError, match="exact publication artifact"):
                    load_publication(self.root, "publication.toml", artifacts_only=True)
                with pytest.raises(ValueError, match="exact publication artifact"):
                    publish_publication(prepared)
                assert output_path.read_bytes() == b"previous artifact\r\n"
        tagged_files = dict(expected_files)
        publish_publication(prepared)
        assert output_path.read_bytes() == expected_files["result.csv"]
        tagged_files = None
        source_inventory = 'current-sources=["revision", "apis.json"]\n'
        harness_inventory = 'current-harness=["bench.py", "input-shared.json"]\n'
        for policy in ("prepare", "existing"):
            for inventory in (source_inventory, harness_inventory, source_inventory + harness_inventory):
                (self.root / "publication.toml").write_text(
                    inventory + config.replace('tag-policy="prepare"', f'tag-policy="{policy}"'), encoding="utf-8", newline="\n"
                )
                with subtests.test(policy=policy, inventory=inventory), pytest.raises(ValueError, match="suite evidence derives current input checks"):
                    load_publication(self.root, "publication.toml", artifacts_only=True)
        (self.root / "input-shared.json").write_bytes(b"changed after acquisition")
        (self.root / "publication.toml").write_text(config, encoding="utf-8", newline="\n")
        with pytest.raises(ValueError, match="differs from measured inputs"):
            load_publication(self.root, "publication.toml", artifacts_only=True)
        (self.root / "publication.toml").write_text(config.replace('tag-policy="prepare"', 'tag-policy="existing"'), encoding="utf-8", newline="\n")
        assert not load_publication(self.root, "publication.toml", artifacts_only=True).glob_checks

    def test_resume_reuses_complete_pair_and_recollects_interrupted_pair(self) -> None:
        selected = plan(self.log, ("shared", "later"))
        checkpoint = self.root / "checkpoint"

        with interrupt_later_measurement(b"new"), pytest.raises(KeyboardInterrupt):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, progress=self.quiet)
        assert (checkpoint / "unit-shared.json").is_file()
        assert not (checkpoint / "unit-later.json").exists()
        original = (checkpoint / "unit-shared.json").read_bytes()
        evidence = measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        assert (checkpoint / "unit-shared.json").read_bytes() == original
        calls = self.log.read_text().splitlines()
        assert calls.count("shared measure old") == 1
        assert calls.count("shared measure new") == 1
        assert calls.count("later measure old") == 2
        assert calls.count("later measure new") == 1
        assert comparison_incompatibilities(evidence, ("baseline", "shared/case"), ("current", "shared/case")) == ()
        assert comparison_incompatibilities(evidence, ("current", "shared/case"), ("current", "later/case"))
        validate_run_policy(evidence, selected, release=True)
        with substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("offline rendering must not run native commands"))):
            assert b"shared/case" in render_run(evidence)

    def test_rejected_resume_preserves_journal_and_detects_ownership_corruption_and_drift(self) -> None:
        selected = plan(self.log, ("shared",))
        checkpoint = self.root / "checkpoint"
        measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, progress=self.quiet)
        original = {path.name: path.read_bytes() for path in checkpoint.iterdir()}
        first = selected.suites[0]
        changed = SuiteMeasurementPlan((replace(first, contract="changed"),))
        with pytest.raises(ValueError, match="identity changed"):
            measure_pair(self.root, changed, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        assert {path.name: path.read_bytes() for path in checkpoint.iterdir()} == original
        events = []
        with (
            substitute("research_repo_tools.measurement.capture_host", returns(replace(HOST, cpu="different"))),
            pytest.raises(ValueError, match="checkpoint observations differ"),
        ):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=ProgressReporter(mode="none", observer=events.append))
        assert (events[-1]["event"], events[-1]["state"], events[-1]["suite"]) == ("failed", "checkpoint", "shared")
        assert {path.name: path.read_bytes() for path in checkpoint.iterdir()} == original
        (checkpoint / ".writer").mkdir()
        with pytest.raises(ValueError, match="writer"):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        (checkpoint / ".writer").rmdir()
        for data in (b'{"unit":', original["unit-shared.json"].replace(b"shared-v1", b"changed-v1")):
            (checkpoint / "unit-shared.json").write_bytes(data)
            with pytest.raises(ValueError):
                measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
            assert (checkpoint / "unit-shared.json").read_bytes() == data

    def test_one_sided_disjoint_semantic_changes_and_presentation(self) -> None:
        selected = plan(self.log, ("new",))
        evidence = measure_pair(self.root, selected, PAIR, progress=self.quiet)
        run = validate_run_evidence(evidence)
        assert isinstance(run, SuiteRun)
        assert dict(run.phases)["baseline"].cases == ()
        assert b"new/case" in render_run(evidence)
        with pytest.raises(ValueError, match="no eligible"):
            validate_run_policy(evidence, selected, release=True)
        both = measure_pair(self.root, plan(self.log), PAIR, progress=self.quiet)
        layout = RunLayout(
            (
                SeriesSelection("shared/baseline", "Baseline", (("case", "shared/case"),)),
                SeriesSelection("shared/current", "Current", (("case", "shared/case"),)),
            ),
            (RunRow("case", "Case"),),
            "median",
            "ns",
            comparisons=(("shared/baseline", "shared/current"),),
        )
        assert "| 1 | 0 |" in render_run_table(both, layout)
        assert b"<svg" in render_run_ratios(both, layout)
        cross_suite = replace(
            layout,
            series=(layout.series[1], SeriesSelection("new/current", "New", (("case", "new/case"),))),
            comparisons=(("shared/current", "new/current"),),
        )
        table = render_run_table(both, cross_suite)
        assert "Selected ratios suppressed" in table and "different collection units" in table
        assert "in the selected suites and phases" in table and "| unavailable | unavailable |" in table
        with pytest.raises(ValueError, match="different collection units"):
            render_run_ratios(both, cross_suite)
        raw = json.loads(both.payload)
        source = raw["units"][0]["observations"]["current"]["source"]
        source["context"]["environment"] = '{"FLAGS":"different"}'
        with pytest.raises(ValueError):
            validate_run_evidence(replace(both, payload=deterministic_json(raw)))

    def test_schema5_backend_and_duplicate_ownership_rejected(self) -> None:
        selected = plan(self.log, ("shared",))
        first = selected.suites[0]
        with pytest.raises(ValueError, match="backend export"):
            replace(first, measurement=replace(first.measurement, backend="worktree"))
        duplicate = SuiteMeasurementPlan((first, replace(first, name="duplicate")))
        with pytest.raises(ValueError, match="duplicate benchmark ownership"):
            measure_pair(self.root, duplicate, PAIR, progress=self.quiet)
        assert " measure " not in self.log.read_text()

    def test_semantically_changed_same_native_id_is_absolute_only(self) -> None:
        first = plan(self.log, ("shared",)).suites[0]
        selected = SuiteMeasurementPlan(
            (replace(first, name="original", before="v1.1.0"), replace(first, name="changed", contract="changed-semantics", since="v1.1.0"))
        )
        evidence = measure_pair(self.root, selected, PAIR, progress=self.quiet)
        assert comparison_incompatibilities(evidence, ("baseline", "shared/case"), ("current", "shared/case"))
        with pytest.raises(ValueError, match="no eligible"):
            validate_run_policy(evidence, selected, release=True)

    def test_cli_checkpoint_offline_promotion_and_readme_retry(self) -> None:
        self._cli_checkpoint_offline_promotion_and_readme_retry()

    def test_cli_scheduled_measurement_report_and_explicit_trial_readme(self) -> None:
        self._cli_checkpoint_offline_promotion_and_readme_retry(scheduled=True)

    def test_release_resume_requires_correctness_before_suite_measurement(self, resources) -> None:
        self._check_release_checkpoint(resources, scheduled=False)

    def test_release_resume_requires_correctness_before_scheduled_measurement(self, resources) -> None:
        self._check_release_checkpoint(resources, scheduled=True)

    def _check_release_checkpoint(self, resources, *, scheduled: bool) -> None:
        from research_repo_tools.performance_release import measure_release, prepare_performance
        from tests.performance.public_preparation_consumer import add_correctness_fixture, fixture

        settings = replace(fixture(self.root), selection=ExplicitPair(PAIR.current, PAIR.baseline), correctness="checks.toml")
        add_correctness_fixture(self.root)
        # A glob can span the checkpoint tree while selecting only an unrelated reference file.
        reference = "unit-shared.json" if scheduled else "events.jsonl"
        (self.root / "scratch").mkdir()
        (self.root / "scratch" / reference).write_bytes(b"reference")
        checks = self.root / "checks.toml"
        checks.write_bytes(checks.read_bytes().replace(b'"source.py"', b'"source.py",' + json.dumps(f"scratch/**/{reference}").encode()))
        declaration = plan(self.log, ("shared",)).document()
        if scheduled:
            declaration.update(schema=6, schedule={"order": "sequential", "trials": 1})
        (self.root / settings.measurement).write_bytes(tomli_w.dumps(declaration).encode())
        selected = load_measurement(self.root, settings.measurement)
        assert isinstance(selected, SuiteMeasurementPlan)
        (self.root / settings.report).write_bytes(b'schema=2\ncurrent="report.md"\narchive="history"\ntitle="Timings"\n')
        revisions = {PAIR.current: "b" * 40, PAIR.baseline: "a" * 40, "HEAD": "b" * 40}
        for module in ("performance_release", "validation"):
            resources.enter_context(substitute(f"research_repo_tools.{module}.resolve_revision", lambda root, ref: revisions[ref]))
        resources.enter_context(substitute("research_repo_tools.performance_release.run_git_bytes", returns(subprocess.CompletedProcess([], 0, b""))))
        resources.enter_context(substitute("research_repo_tools.release_assets._require_local_checkout", returns(None)))
        prepare_performance(self.root, settings)

        def measured_phases():
            return [line for line in self.log.read_bytes().splitlines() if b" measure " in line]

        def journal(name):
            return {path.name: path.read_bytes() for path in (self.root / name).iterdir()}

        ungated, gated = "scratch/ungated", "scratch/gated"
        measure_pair(self.root, selected, PAIR, checkpoint=self.root / ungated, progress=self.quiet)
        original = journal(ungated)
        phases = [b"shared measure old", b"shared measure new"]
        assert measured_phases() == phases
        with pytest.raises(ValueError, match="checkpoint identity changed"):
            measure_release(self.root, settings, checkpoint=ungated, resume=True, progress=self.quiet)
        assert measured_phases() == phases
        assert journal(ungated) == original
        assert not (self.root / settings.payload).exists()

        # Interrupt after sampling so that the next release must recover the original observations.
        with substitute("research_repo_tools.performance_acquisition.publish_evidence", raises(InterruptedError())), pytest.raises(InterruptedError):
            measure_release(self.root, settings, checkpoint=gated, progress=self.quiet)
        original = journal(gated)
        assert measured_phases() == phases * 2
        source = self.root / "source.py"
        tested = source.read_bytes()
        source.write_bytes(tested + b"# changed correctness fixture\n")
        with pytest.raises(ValueError, match="checkpoint identity changed"):
            measure_release(self.root, settings, checkpoint=gated, resume=True, progress=self.quiet)
        assert journal(gated) == original
        assert measured_phases() == phases * 2
        assert not (self.root / settings.payload).exists()
        source.write_bytes(tested)
        measure_release(self.root, settings, checkpoint=gated, resume=True, progress=self.quiet)
        assert journal(gated) == original
        assert measured_phases() == phases * 2
        retained = parse_evidence((self.root / settings.payload).read_bytes(), (self.root / settings.manifest).read_bytes())
        validate_run_policy(retained, selected, release=True)

    def test_first_release_retains_one_acquisition_and_reuses_exact_archive(self, capsys) -> None:
        from research_repo_tools.complete_runs import RUN_SCHEMA_V6
        from research_repo_tools.run_reports import load_latest_run

        declaration = plan(self.log, ("shared",), owner="local").document()
        inventory = {
            **self.revisions["v1.1.0"],
            "measurement.toml": tomli_w.dumps(declaration).encode(),
            "report.toml": b'schema=2\ncurrent="docs/first.md"\narchive="docs/runs"\ntitle="First release timings"\n',
        }
        for name, data in inventory.items():
            (self.root / name).write_bytes(data)
        owner = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve() / "owner record"
        command = [
            "--root",
            str(self.root),
            "performance",
            "first-release",
            "measurement.toml",
            "--repository",
            "example/library",
            "--report",
            "report.toml",
            "--payload",
            "scratch/run.json",
            "--manifest",
            "scratch/evidence.json",
            "--owner",
            str(owner),
            "--progress",
            "none",
        ]
        prior = {"id": 1, "tag_name": "v1.0.0", "draft": False, "prerelease": False, "published_at": "2026-01-01T00:00:00Z"}
        selected = set(inventory)

        def reject_history(reason):
            assert main(command) == 1
            streams = capsys.readouterr()
            assert streams.out == "" and reason in streams.err
            assert not self.log.exists()
            assert not owner.exists()
            assert not (self.root / "scratch").exists()

        with (
            substitute("research_repo_tools.release_validation.api", Recorder()) as provider,
            substitute("research_repo_tools.source_exports.select_files", lambda root, **kwargs: tuple(sorted(selected))),
            substitute("research_repo_tools.dependency_provenance.check_release_dependencies", returns(None)),
        ):
            provider.action = raises(OSError("release history unavailable"))
            reject_history("release history unavailable")
            provider.action = returns([prior])
            reject_history("requires empty stable published release history")
            drafts = [{**prior, "draft": True, "id": index} for index in range(2, 102)]
            pages = {"releases?per_page=100&page=1": drafts, "releases?per_page=100&page=2": [prior]}
            provider.calls.clear()
            provider.action = lambda endpoint, *, repository: pages[endpoint]
            reject_history("requires empty stable published release history")
            assert provider.calls == [expected_call(endpoint, repository="example/library") for endpoint in pages]
            provider.action = returns([{**prior, "draft": True}])
            baseline_only = json.loads(json.dumps(declaration))
            for suite in baseline_only["suites"]:
                suite["measurement"]["series"] = [series for series in suite["measurement"]["series"] if series["phase"] == "baseline"]
            (self.root / "measurement.toml").write_bytes(tomli_w.dumps(baseline_only).encode())
            with (
                substitute(
                    "research_repo_tools.performance_acquisition.measure_and_retain", Recorder(raises(AssertionError("invalid plan must not acquire")))
                ) as acquire,
                redirect_stderr(io.StringIO()) as errors,
            ):
                assert main(command) != 0
                assert "at least one current-phase series" in errors.getvalue()
                assert not acquire.calls
            assert not self.log.exists()
            assert not owner.exists()
            assert not (self.root / "scratch/run.json").exists()
            assert not (self.root / "scratch/evidence.json").exists()
            (self.root / "measurement.toml").write_bytes(inventory["measurement.toml"])
            assert main(command) == 0
            assert self.log.read_bytes().count(b"shared measure") == 1
            raw = ((owner / "run.json").read_bytes(), (owner / "evidence.json").read_bytes())
            retained = parse_evidence(*raw)
            assert retained.payload_schema == RUN_SCHEMA_V6
            assert tuple(dict(retained.sources)) == ("current",)
            layout = RunLayout((SeriesSelection("shared/current", "Current", (("case", "shared/case"),)),), (RunRow("case", "Case"),), "median", "ns")
            assert "Confidence level: 95%." in render_run_table(retained, layout, style=RunTableStyle(timing_legend=True))
            assert serialize_evidence(load_latest_run(self.root, "docs/runs")) == raw
            report = (self.root / "docs/first.md").read_bytes()
            assert b"no published predecessor" in report
            assert b"measured source is a working-tree snapshot" in report
            assert re.search(rb"listed revision is its base\s+commit", report) is not None
            assert b"measured source SHA-256 identifies the snapshot" in report
            for _, _, _, source in parse_suite_run(retained).observations:
                assert source.source_sha256 is not None
                assert source.revision.encode() in report
                assert source.source_sha256.encode() in report
            assert b"| Baseline |" not in report
            policy = parse_candidate_policy((owner / "policy.json").read_bytes())
            assert policy.first_release
            assert policy.commit is None
            (shared,) = policy.measurement.suites
            later = replace(shared, name="later", since="v1.2.0")
            extended = replace(policy.measurement, suites=(shared, later))
            assert replace(policy, measurement=extended).observations == policy.observations
            with pytest.raises(ValueError, match="every available suite in every trial"):
                replace(policy, measurement=replace(extended, suites=(shared, replace(later, since=policy.tag))))
            assert acquisition_assertion_digest(policy) == (owner / "acquisition.sha256").read_text(encoding="ascii").strip()
            receipt = (owner / "publication.json").read_bytes()
            assert hashlib.sha256(receipt).hexdigest() == (owner / "publication.sha256").read_text(encoding="ascii").strip()
            with substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("retained retry must not acquire"))):
                assert main([*command, "--retained"]) == 0
                provider.action = returns([prior])
                assert main([*command, "--retained"]) != 0
                provider.action = returns([])
                selected.update(name for name in json.loads(receipt)["outputs"])
                final = {name: (self.root / name).read_bytes() for name in selected}
                policy = replace(policy, commit="c" * 40)
                native = NATIVE_POLICY
                with (
                    substitute("research_repo_tools.source_exports._git", git_model({**self.revisions, "final": final})),
                    substitute("research_repo_tools.candidate_reuse.require_release_checkout", returns(None)),
                    substitute("research_repo_tools.candidate_reuse.verify_release_evidence", returns(b"{}")),
                ):
                    accepted = verify_candidate_release(
                        self.root,
                        retained,
                        policy,
                        native,
                        lambda endpoint: [],
                        acquisition_sha256=acquisition_assertion_digest(policy),
                        publication_receipt=receipt,
                        publication_sha256=hashlib.sha256(receipt).hexdigest(),
                    )
                (owner / "final-policy.json").write_bytes(serialize_candidate_policy(policy))
                (owner / "acceptance.json").write_bytes(accepted)
                publish_publication(plan_candidate_archive(owner, "run.json", "evidence.json", "final-policy.json", "acceptance.json", "benchmark.tar.gz"))
                assert serialize_evidence(verify_candidate_archive(owner / "benchmark.tar.gz", policy, accepted)) == raw
                self._verify_candidate_attachment_commands(owner, policy)

    def acquire_series(self, declaration: SuiteMeasurementPlan, selection: SeriesBaseline | SeriesPair):
        """Acquire against a modeled provider with one older stable release and the real suite runner."""
        name = selection.history.declaration
        ((tag, identifier, commit, contract),) = selection.history.releases
        historical = selection.history.previous
        if contract is not None and historical is None:
            assert declaration.benchmark_series is not None
            historical = PublishedWorkloads(declaration.benchmark_series, tuple((s.name, s.contract) for s in declaration.suites))
            assert historical.digest == contract
        configuration = declaration.document()
        if declaration.schedule is not None:
            configuration["schedule"] = {key: value for key, value in declaration.schedule.document().items() if value is not None}
        files = {**self.revisions[PAIR.current], name: tomli_w.dumps(configuration).encode()}
        (self.root / name).parent.mkdir()
        for path, data in files.items():
            (self.root / path).write_bytes(data)
        release = {"id": identifier, "tag_name": tag, "draft": False, "prerelease": False, "published_at": "2026-01-01T00:00:00Z"}
        endpoints = {
            "releases?per_page=100&page=1": [release],
            f"git/ref/tags/{tag}": {"ref": f"refs/tags/{tag}", "object": {"type": "commit", "sha": commit}},
        }
        with (
            substitute("research_repo_tools.source_exports.select_files", returns(tuple(sorted(files)))),
            substitute("research_repo_tools.benchmark_series._tagged_contract", returns(historical)),
        ):
            measure_and_retain(
                self.root,
                name,
                selection,
                payload="run.json",
                manifest="manifest.json",
                working_tree=True,
                read_release=endpoints.__getitem__,
                progress=self.quiet,
            )
        payload, manifest = ((self.root / path).read_bytes() for path in ("run.json", "manifest.json"))
        return parse_evidence(payload, manifest)

    def acquire_series_baseline(self):
        series = BenchmarkSeries("shared", PAIR.current, (("shared", ("shared/case",)),))
        declaration = replace(plan(self.log, ("shared",)), benchmark_series=series)
        history = SeriesHistory(series.declaration, ((PAIR.baseline, 1, "a" * 40, None),))
        return self.acquire_series(declaration, SeriesBaseline(PAIR.current, history)), history

    @pytest.mark.parametrize("lock_scope", ["harness", "export"])
    def test_publish_verified_peer_archives_from_shared_working_tree(self, capsys, lock_scope):
        packages = []
        archives = {}
        for name, version, commit in (("left", "2.0.0", "c" * 40), ("right", "3.0.0", "d" * 40)):
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w:gz") as crate:
                for member, data in (
                    ("Cargo.toml", tomli_w.dumps({"package": {"name": name, "version": version}}).encode()),
                    (".cargo_vcs_info.json", deterministic_json({"git": {"sha1": commit}, "path_in_vcs": "crates/" + name})),
                ):
                    info = tarfile.TarInfo(f"{name}-{version}/{member}")
                    info.size = len(data)
                    crate.addfile(info, io.BytesIO(data))
            payload = buffer.getvalue()
            path = self.root / f"{name} library.crate"
            path.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            packages.append({"name": name, "version": version, "checksum": digest, "source": "registry+https://example.test"})
            archives[name] = (path, version, commit, digest)
        cases = ("project", "left", "right")
        settings = plan(self.log, ("shared",), owner="local").document()
        measurement = settings["suites"][0]["measurement"]
        measurement.update(
            harness=[*measurement["harness"], "Cargo.lock", "view.toml", "pyproject.toml"],
            dependencies={name: "Cargo.lock" for name in archives},
            series=[{"name": name, "phase": "current", "rows": {"one": name}} for name in cases],
        )
        if lock_scope == "export":
            measurement["dependency-records"] = measurement.pop("dependencies")
            measurement["harness"].remove("Cargo.lock")
            measurement["sources"] = [*measurement["sources"], "Cargo.lock"]
        measurement["raw-files"] = []
        for phase in measurement["phases"].values():
            del phase["discovery"]
            phase.update(command=[sys.executable, "bench.py", "--counts", json.dumps(dict.fromkeys(cases, 2))], expected=cases)
        series = BenchmarkSeries("shared", PAIR.current, (("shared", cases),))
        declaration = replace(parse_suite_plan(json.loads(deterministic_json(settings))), benchmark_series=series)
        history = SeriesHistory(series.declaration, ((PAIR.baseline, 1, "a" * 40, None),))
        view = {
            "schema": 2,
            "archive": "history",
            "measurement": series.declaration,
            "release": True,
            "document": "README.md",
            "begin": "<!-- BEGIN -->",
            "end": "<!-- END -->",
            "csv": "results.csv",
            "unit": "ns",
            "statistic": "median",
            "plot": {"path": "results.svg", "title": "Timings", "x-label": "Size", "y-label": "Time"},
            "table": {"row-heading": "Dimension", "timing-legend": True},
            "rows": [{"key": "one", "label": "1", "coordinate": 1}],
            "series": [
                {"name": f"shared/{name}", "label": name, "label-version": "release" if name == "project" else f"dependency.{name}", "rows": {"one": name}}
                for name in cases
            ],
            "provenance": {"current": {"release": PAIR.current, "revision": "b" * 40}},
            "references": [
                {"path": "Cargo.toml", "pattern": '^version="(?P<value>[^"]+)"$', "source": "version"},
                {"path": "version.txt", "pattern": "^(?P<value>v.*)$", "source": "tag"},
            ],
        }
        (self.root / "src").mkdir()
        self.revisions[PAIR.current].update(
            {
                "src/point.txt": b"5",
                "Cargo.lock": tomli_w.dumps({"package": packages}).encode(),
                "view.toml": tomli_w.dumps(view).encode(),
                "pyproject.toml": b'[project]\ndependencies=["research-repo-tools==0.3.7"]\n',
                "version.txt": b"v1.1.0\n",
                "README.md": b"# Timings\n<!-- BEGIN -->\nold\n<!-- END -->\n",
            }
        )
        evidence = self.acquire_series(declaration, SeriesBaseline(PAIR.current, history))
        (self.root / "report.toml").write_bytes(b'schema=2\ncurrent="report.md"\narchive="history"\ntitle="Timings"\n')
        publish_publication(load_run_report_plan(self.root, "report.toml", payload="run.json", manifest="manifest.json"))
        original = snapshot(self.root / "history")
        command = ["--root", str(self.root), "performance", "publish", "view.toml"]
        pairs = {f"shared/{name}": path.name for name, (path, *_) in archives.items()}
        options = [value for key, path in pairs.items() for value in ("--crate-archive", key, path)]
        with substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("publication must not reacquire"))):
            assert main(command) == 0

            def rows():
                return list(csv.DictReader(io.StringIO((self.root / "results.csv").read_bytes().decode())))

            def plot():
                return ET.fromstring((self.root / "results.svg").read_bytes())

            before = rows()
            coordinates = [point.attrib for point in plot().iterfind(".//{*}circle")]
            assert all(row["revision"] == row["source_sha256"] == "" for row in before[1:])
            assert main([*command, *options]) == 0, capsys.readouterr().err
            assert main([*command, *options, "--check"]) == 0
            assert main([*command, *options]) == 0
        table = " ".join((self.root / "README.md").read_text(encoding="utf-8").split())
        assert table.count("working-tree snapshot") == 1
        assert "All 3 shared measurements" in table and "1 dimension and 3 libraries" in table
        assert "ratio" not in table.lower() and "reduction" not in table.lower()
        assert "Complete run evidence" in table and "Selected timings CSV" in table
        assert "supplemental" in table.lower()
        result = rows()
        assert len(result) == len(coordinates) == 3
        assert [point.attrib for point in plot().iterfind(".//{*}circle")] == coordinates
        assert result[0]["revision"] == "b" * 40
        assert result[0]["source_kind"] == "working-tree"
        for old, new in zip(before, result, strict=True):
            assert new["run_id"] == run_identity(evidence)
            assert new["release"] == PAIR.current and new["harness_sha256"] == result[0]["harness_sha256"]
            for field in ("series", "label", "phase", "benchmark", "point", "lower", "upper", "confidence_level"):
                assert new[field] == old[field]
        for row, (name, (_, version, commit, digest)) in zip(result[1:], archives.items(), strict=True):
            assert (row["dependency"], row["version"], row["revision"], row["source_sha256"], row["source_kind"]) == (
                name,
                version,
                commit,
                digest,
                "crate-archive",
            )
            group = plot().find(f".//{{*}}g[@data-series='shared/{name}']")
            assert group is not None
            for text in (table, plot().findtext("{*}desc", ""), group.findtext("{*}circle/{*}title", "")):
                assert f"{name} {version}" in text and commit in text and digest in text
            assert commit[:12] in group.findtext("{*}text", "")
            assert "b" * 12 not in "".join(group.itertext())
        outputs = {self.root / path: (self.root / path).read_bytes() for path in ("README.md", "results.csv", "results.svg")}
        pending = load_publication(self.root, "view.toml", crate_archives=pairs)
        with pytest.raises(ValueError, match="right crate archive checksum"):
            load_publication(self.root, "view.toml", artifacts_only=True, crate_archives={**pairs, "shared/right": pairs["shared/left"]})
        # The measured input appears only on a second read. The captured and final bytes both differ.
        workload = self.root / "input-shared.json"
        observations = iter((b"[9]", workload.read_bytes()))
        read = Path.read_bytes
        with attribute(Path, "read_bytes", lambda path: next(observations, b"[9]") if path == workload else read(path)):
            with pytest.raises(ValueError, match="supplemental harness fingerprint"):
                load_publication(self.root, "view.toml", artifacts_only=True, crate_archives=pairs)
        for invalid in ("shared/project", "unselected"):
            with pytest.raises(ValueError, match="selected dependency"):
                load_publication(self.root, "view.toml", crate_archives={invalid: archives["left"][0].name})
        left = archives["left"][0]
        left.write_bytes(archives["right"][0].read_bytes())
        with pytest.raises(ValueError, match="changed after planning"):
            publish_publication(pending)
        with pytest.raises(ValueError, match="checksum"):
            load_publication(self.root, "view.toml", crate_archives=pairs)
        assert main([*command, *options, *options[:3]]) == 1
        assert "duplicate" in capsys.readouterr().err
        (self.root / "Cargo.lock").write_bytes(b"# different bytes\n" + (self.root / "Cargo.lock").read_bytes())
        if lock_scope == "export":
            with pytest.raises(ValueError, match="original exported lockfile"):
                load_publication(self.root, "view.toml", artifacts_only=True, crate_archives=pairs)
        else:
            with pytest.raises(ValueError, match="harness"):
                load_publication(self.root, "view.toml", crate_archives=pairs)
        assert {path: path.read_bytes() for path in outputs} == outputs
        assert snapshot(self.root / "history") == original

    def test_series_history_owns_immutable_release_records(self):
        row = ["v1.0.0", 1, "a" * 40, None]
        rows = [row]
        history = SeriesHistory("benchmark-series/shared.toml", cast(Any, rows))
        before = history.context_value()
        row[2] = "b" * 40
        rows.clear()
        assert history.context_value() == before

    def test_retained_series_baseline_requires_consistent_history_and_absolute_timings(self, subtests):
        evidence, history = self.acquire_series_baseline()
        run = parse_suite_run(evidence)
        assert evidence.payload_schema == run.schema == RUN_SCHEMA_V7
        assert run.series_baseline and not run.comparison_skipped
        assert run.mode is SuiteRunMode.SERIES_BASELINE
        with pytest.raises(ValueError, match="declared series mode"):
            replace(run, mode=SuiteRunMode.FIRST_RELEASE)
        observation = ("current", "shared/case")
        with subtests.test("comparison eligibility"):
            assert comparison_incompatibilities(evidence, observation, observation)
        source = dict(evidence.sources)["current"]
        for invalid, reason in (
            (replace(history, declaration="benchmark-series/other.toml"), "declaration path"),
            (replace(history, releases=(("v2.0.0", 1, "a" * 40, None),)), "newer than published"),
        ):
            context = {**dict(source.context), "benchmark-series-selection": invalid.context_value()}
            changed = replace(source, context=tuple(context.items()))
            with subtests.test(history=invalid), pytest.raises(ValueError, match=reason):
                parse_suite_run(replace(evidence, sources=(("current", changed),)))

    def test_current_only_series_baseline_cannot_supply_a_paired_trial(self):
        from research_repo_tools.scheduled_runs import SCHEDULED_RUN_SCHEMA

        evidence, _ = self.acquire_series_baseline()
        payload, manifest = serialize_evidence(evidence)
        run = parse_suite_run(evidence)
        unit = run.units[0]
        schedule = TrialSchedule(1, SequentialOrder())
        trial = {
            "trial": 1,
            "session": "f" * 32,
            "order": list(schedule.phases[0]),
            "started_ns": unit["started_ns"],
            "finished_ns": unit["finished_ns"],
            "receipts": [{"suite": "shared", "phase": "current", "started_ns": unit["started_ns"], "finished_ns": unit["finished_ns"]}],
            "payload": base64.b64encode(payload).decode("ascii"),
            "manifest": base64.b64encode(manifest).decode("ascii"),
            "identity": run_identity(evidence),
        }
        outer = {"schema": SCHEDULED_RUN_SCHEMA, "declaration": replace(run.plan, schedule=schedule).document(), "trials": [trial]}
        with pytest.raises(ValueError, match="paired suite runs"):
            parse_scheduled_run(replace(evidence, payload=deterministic_json(outer), payload_schema=SCHEDULED_RUN_SCHEMA))

    def test_current_only_successor_rejects_a_paired_preparation(self):
        from research_repo_tools.performance_release import Preparation

        history = SeriesHistory("benchmark-series/shared.toml", ((PAIR.baseline, 1, "a" * 40, "0" * 64),), "current-only")
        pair = SeriesPair(PAIR.current, PAIR.baseline, history)
        with pytest.raises(ValueError, match="current-only"):
            Preparation("example/library", history.declaration, "0" * 64, "1.1.0", pair, "b" * 40, "a" * 40, True, order="version")
        with pytest.raises(ValueError, match="cannot include a baseline revision"):
            Preparation(
                "example/library", history.declaration, "0" * 64, "1.1.0", SeriesBaseline(PAIR.current, history), "b" * 40, "a" * 40, True, order="version"
            )

    def test_series_successor_omits_history_but_requires_current_peer_and_full_inventory(self):
        from research_repo_tools.source_exports import capture_source

        series = BenchmarkSeries("shared", PAIR.baseline, (("shared", ("shared/case",)), ("later", ("later/case",))))
        declaration = replace(plan(self.log, ("shared", "later")), benchmark_series=series, history_policy="current-only")
        history = SeriesHistory(series.declaration, ((PAIR.baseline, 1, "a" * 40, series_contract(declaration)),), "current-only")
        selection = history.selection(declaration, PAIR.current)
        assert isinstance(selection, SeriesBaseline)

        def current_only(root, reference="HEAD", *, working_tree=False):
            assert reference == "HEAD" and working_tree, "unexpected historical source capture"
            return capture_source(root, reference, working_tree=working_tree)

        captures = self.stack.enter_context(substitute("research_repo_tools.suite_measurement.capture_source", Recorder(current_only)))
        with pytest.raises(ValueError, match="paired measurement differs"):
            measure_suites(self.root, declaration, SeriesPair(PAIR.current, PAIR.baseline, history), working_tree=True, progress=self.quiet)
        evidence = self.acquire_series(declaration, selection)
        assert captures.calls
        validate_run_policy(evidence, declaration, release=True)
        run = parse_suite_run(evidence)
        assert evidence.payload_schema == run.schema == RUN_SCHEMA_V7
        assert run.comparison_skipped and not run.series_baseline
        assert run.history == history
        source = dict(evidence.sources)["current"]
        for invalid in (replace(history, releases=()), replace(history, policy="paired")):
            changed = replace(source, context=tuple({**dict(source.context), "benchmark-series-selection": invalid.context_value()}.items()))
            with pytest.raises(ValueError, match="implicit reset|history policy"):
                parse_suite_run(replace(evidence, sources=(("current", changed),)))
        assert {name for name, phase, _, _ in run.observations if phase == "current"} == {"shared", "later"}
        assert b"old" not in self.log.read_bytes()
        for damage in ("gate", "incomplete", "corrupt"):
            invalid = json.loads(evidence.payload)
            observation = invalid["units"][1]["observations"]["current"]
            if damage == "gate":
                observation["source"]["context"]["gate-status"] = "failed"
            elif damage == "incomplete":
                observation["sample"]["cases"][0]["sample"] = base64.b64encode(b'{"iters":[1],"times":[1]}').decode()
            else:
                observation["sample"]["cases"][0]["estimates"] = "!"
            with pytest.raises(ValueError, match="gate|sample|count|base64|complete"):
                validate_run_policy(replace(evidence, payload=deterministic_json(invalid)), declaration, release=True)
        assert b"Historical comparison was not requested" in render_run(evidence)
        assert b"Baseline / current" not in render_run(evidence)
        assert comparison_incompatibilities(evidence, ("current", "shared/case"), ("current", "later/case"))
        raw = json.loads(evidence.payload)
        raw["units"].pop()
        with pytest.raises(ValueError, match="unit inventory"):
            parse_suite_run(replace(evidence, payload=deterministic_json(raw)))
        with pytest.raises(ValueError, match="declaration|policy"):
            validate_run_policy(evidence, replace(declaration, history_policy="paired"), release=True)

    @pytest.fixture
    def compatible_history(self):
        # Native discovery still lists an old case. The benchmark command is
        # configured to time only the stable case in both revisions.
        self.revisions[PAIR.baseline]["apis.json"] = b'{"shared":{"extra_cases":["shared/retired"]}}'
        series = BenchmarkSeries("shared", PAIR.baseline, (("shared", ("shared/case",)),))
        previous = PublishedWorkloads(replace(series, workloads=(("shared", ("shared/case", "shared/retired")),)), (("shared", "shared-v1"),))
        selected = replace(plan(self.log, ("shared",)), benchmark_series=series, history_policy="compatible", schedule=TrialSchedule(1, SequentialOrder()))
        history = SeriesHistory(series.declaration, ((PAIR.baseline, 1, "a" * 40, previous.digest),), "compatible", previous)
        return selected, history

    @pytest.mark.parametrize("per_case", [False, True])
    def test_compatible_history_restricts_native_discovery_within_one_suite(self, compatible_history, per_case):
        selected, history = compatible_history
        if per_case:
            (suite,) = selected.suites
            baseline = suite.measurement.baseline
            counts = PerCaseCounts((("shared/case", 2), ("shared/retired", 7)))
            measured = replace(suite.measurement, baseline=replace(baseline, policy=replace(baseline.policy, sampling=counts)))
            selected = replace(selected, suites=(replace(suite, measurement=measured),))
        evidence = self.acquire_series(selected, history.selection(selected, PAIR.current))
        validate_run_policy(evidence, selected, release=True)
        trial = select_trial(evidence, 1)
        run = parse_suite_run(trial)
        _, sample, source = run.observation("baseline", "shared/case")
        assert json.loads(dict(source.context)["discovery-inventory"])["suites"]["shared"] == ["shared/case", "shared/retired"]
        assert sample.policy.expected == ("shared/case",)
        if per_case:
            assert sample.policy.sampling == PerCaseCounts((("shared/case", 2),))
        assert not comparison_incompatibilities(trial, ("baseline", "shared/case"), ("current", "shared/case"))
        assert b"shared/retired: retired workload" in render_run(evidence)
        layout = RunLayout((SeriesSelection("shared/current", "Current", (("case", "shared/case"),)),), (RunRow("case", "Case"),), "median", "ns")
        table = render_run_table(trial, layout)
        assert "shared/retired: retired workload.\n\nMeasured series\n\n- Current" in table
        damaged = json.loads(trial.payload)
        context = damaged["units"][0]["observations"]["baseline"]["source"]["context"]
        inventory = json.loads(context["discovery-inventory"])
        inventory["suites"]["shared"] = ["shared/retired"]
        context["discovery-inventory"] = json.dumps(inventory, sort_keys=True)
        with pytest.raises(ValueError, match="omits required"):
            parse_suite_run(replace(trial, payload=deterministic_json(damaged)))

    def test_compatible_history_requires_counts_and_discovery_for_selected_cases(self, compatible_history):
        selected, _ = compatible_history
        policy = selected.suites[0].measurement.baseline.policy
        assert isinstance(policy, DiscoveryPolicy)
        inventory = ("shared/case", "shared/retired")
        counts = PerCaseCounts((("shared/retired", 7),))
        with pytest.raises(ValueError, match="sample count inventory differs"):
            replace(policy, sampling=counts).resolve(inventory, selection=("shared/case",))
        with pytest.raises(ValueError, match="sample count inventory differs"):
            replace(policy, sampling=counts).resolve(inventory)
        with pytest.raises(ValueError, match="baseline discovery omits required IDs"):
            policy.resolve(("shared/retired",), selection=("shared/case",))

    def test_compatible_fixed_baseline_rejects_retired_cases_before_preparation(self, compatible_history):
        selected, history = compatible_history
        (suite,) = selected.suites
        fixed = CompletePolicy(("shared/case", "shared/retired"), sampling=UniformCount(2))
        measured = replace(suite.measurement, baseline=replace(suite.measurement.baseline, policy=fixed))
        selected = replace(selected, suites=(replace(suite, measurement=measured),))
        with pytest.raises(ValueError, match="fixed baseline"):
            self.acquire_series(selected, history.selection(selected, PAIR.current))
        assert not self.log.exists()

    def test_compatible_fixed_baseline_rechecks_the_intersection_on_replay(self, compatible_history):
        from research_repo_tools.trial_recovery import replay_trial

        selected, history = compatible_history
        (suite,) = selected.suites
        fixed = CompletePolicy(("shared/case",), sampling=UniformCount(2))
        measured = replace(suite.measurement, baseline=replace(suite.measurement.baseline, policy=fixed))
        selected = replace(selected, suites=(replace(suite, measurement=measured),))
        evidence = self.acquire_series(selected, history.selection(selected, PAIR.current))
        validate_run_policy(evidence, selected, release=True)
        segment = json.loads(evidence.payload)["trials"][0]["lifecycle"]["events"][0]
        assert replay_trial([segment], selected, 1, history=history).prepared is not None
        # If the retired case returns, it must also appear in the prepared baseline.
        assert history.previous is not None
        expanded = replace(selected, benchmark_series=history.previous.series)
        with pytest.raises(ValueError, match="fixed baseline"):
            replay_trial([segment], expanded, 1, history=history)

    def test_compatible_history_rejects_inconsistent_declarations(self, compatible_history):
        selected, history = compatible_history
        assert history.previous is not None
        with pytest.raises(ValueError, match="requires a declared benchmark series"):
            replace(selected, benchmark_series=None)
        with pytest.raises(ValueError, match="unscheduled"):
            replace(selected, history_policy="current-only")
        with pytest.raises(ValueError, match="unexpected predecessor inventory"):
            replace(history, policy="current-only")
        with pytest.raises(ValueError, match="historical contracts differ"):
            replace(history.previous, contracts=(("other", "shared-v1"),))

    def test_compatible_history_omits_ratio_when_correctness_gates_differ(self, compatible_history):
        selected, history = compatible_history
        (suite,) = selected.suites
        baseline = suite.measurement.baseline
        gate = (baseline.gate[0], "-I", *baseline.gate[1:])
        measured = replace(suite.measurement, baseline=replace(baseline, gate=gate))
        selected = replace(selected, suites=(replace(suite, measurement=measured),))
        evidence = self.acquire_series(selected, history.selection(selected, PAIR.current))
        validate_run_policy(evidence, selected, release=True)
        trial = select_trial(evidence, 1)
        assert "correctness protocols differ" in comparison_incompatibilities(trial, ("baseline", "shared/case"), ("current", "shared/case"))
        line = next(line for line in render_run(evidence).splitlines() if line.startswith(b"| shared/case |"))
        assert b"unavailable" in line and b"correctness protocols differ" in line

    def test_compatible_history_keeps_absolute_timings_when_no_workloads_overlap(self, compatible_history):
        selected, history = compatible_history
        assert history.previous is not None
        retired = replace(history.previous.series, workloads=(("shared", ("shared/retired",)),))
        previous = replace(history.previous, series=retired)
        history = replace(history, previous=previous, releases=((PAIR.baseline, 1, "a" * 40, previous.digest),))
        evidence = self.acquire_series(selected, history.selection(selected, PAIR.current))
        validate_run_policy(evidence, selected, release=True)
        trial = parse_suite_run(select_trial(evidence, 1))
        assert [(name, phase) for name, phase, _, _ in trial.observations] == [("shared", "current")]
        report = render_run(evidence)
        assert b"shared/case: no shared workloads" in report
        assert b"shared/retired: retired workload" in report

    def test_compatible_history_distinguishes_changed_new_and_retired_cases(self):
        self.revisions[PAIR.current]["apis.json"] = b'{"shared":{"estimate":10},"later":{},"new":{}}'
        old = BenchmarkSeries("shared", PAIR.baseline, tuple((name, (f"{name}/case",)) for name in ("shared", "later", "removed")))
        previous = PublishedWorkloads(old, (("shared", "shared-v1"), ("later", "obsolete"), ("removed", "removed-v1")))
        names = ("shared", "later", "new")
        series = replace(old, workloads=tuple((name, (f"{name}/case",)) for name in names))
        selected = replace(plan(self.log, names), benchmark_series=series, history_policy="compatible", schedule=TrialSchedule(1, SequentialOrder()))
        history = SeriesHistory(series.declaration, ((PAIR.baseline, 1, "a" * 40, previous.digest),), "compatible", previous)
        evidence = self.acquire_series(selected, history.selection(selected, PAIR.current))
        validate_run_policy(evidence, selected, release=True)
        report = render_run(evidence)
        for reason in (b"later/case: semantic contract changed", b"removed/case: retired workload", b"new/case: new suite"):
            assert reason in report
        trial = select_trial(evidence, 1)
        assert not comparison_incompatibilities(trial, ("baseline", "shared/case"), ("current", "shared/case"))
        assert [(name, phase) for name, phase, _, _ in parse_suite_run(trial).observations if phase == "baseline"] == [("shared", "baseline")]
        line = next(line for line in report.splitlines() if line.startswith(b"| shared/case |"))
        assert float(line.split(b"|")[-2]) == 0.5
        different = json.loads(trial.payload)
        context = different["units"][0]["observations"]["current"]["source"]["context"]
        context["host"] = json.dumps({**json.loads(context["host"]), "cpu": "different host"})
        changed = replace(trial, payload=deterministic_json(different))
        validate_run_policy(changed, replace(selected, schedule=None), release=True)
        suppressed = next(line for line in render_run(changed).splitlines() if line.startswith(b"| shared/case |"))
        assert b"unavailable" in suppressed.split(b"|")[-2] and b"host" in suppressed
        assert b"later compile old" not in self.log.read_bytes() and b"new compile old" not in self.log.read_bytes()
        assert self.log.read_bytes().count(b" measure new") == 3
        with pytest.raises(ValueError, match="inventory differs"):
            replace(history, previous=replace(previous, contracts=tuple((name, name + "-v1") for name, _ in previous.contracts)))

    def test_series_measurement_checks_the_published_baseline_commit_before_sampling(self):
        series = BenchmarkSeries("shared", PAIR.baseline, (("shared", ("shared/case",)),))
        declaration = replace(plan(self.log, ("shared",)), benchmark_series=series, schedule=TrialSchedule(1, SequentialOrder()))
        # The local model resolves the previous release to 'a' * 40. History records a different commit.
        history = SeriesHistory(series.declaration, ((PAIR.baseline, 1, "c" * 40, series_contract(declaration)),))
        with pytest.raises(ValueError, match="predecessor"):
            self.acquire_series(declaration, SeriesPair(PAIR.current, PAIR.baseline, history))
        assert not self.log.exists()

    def test_paired_series_retains_the_same_published_selection_for_both_phases(self):
        series = BenchmarkSeries("shared", PAIR.baseline, (("shared", ("shared/case",)),))
        declaration = replace(plan(self.log, ("shared",)), benchmark_series=series, schedule=TrialSchedule(1, SequentialOrder()))
        history = SeriesHistory(series.declaration, ((PAIR.baseline, 1, "a" * 40, series_contract(declaration)),))
        evidence = self.acquire_series(declaration, SeriesPair(PAIR.current, PAIR.baseline, history))
        trial = select_trial(evidence, 1)
        run = parse_suite_run(trial)
        assert {phase for _, phase, _, _ in run.observations} == {"baseline", "current"}
        assert self.log.read_bytes().count(b"shared measure") == 2
        sources = dict(trial.sources)
        baseline = sources["baseline"]
        sources["baseline"] = replace(baseline, context=tuple((key, value) for key, value in baseline.context if key != "benchmark-series-selection"))
        with pytest.raises(ValueError, match="same benchmark series selection"):
            parse_suite_run(replace(trial, sources=tuple(sources.items())))

    def test_series_readme_accepts_explicit_current_identity_without_preparation(self):
        evidence, history = self.acquire_series_baseline()
        (self.root / "workflow.toml").write_bytes(
            tomli_w.dumps(
                {
                    "schema": 1,
                    "repository": "example/library",
                    "measurement": history.declaration,
                    "order": "version",
                    "publication": "readme.toml",
                    "report": "report.toml",
                    "preparation": "absent.json",
                    "payload": "run.json",
                    "manifest": "manifest.json",
                }
            ).encode()
        )
        (self.root / "README.md").write_bytes(b"<!-- BEGIN -->\nold\n<!-- END -->\n")
        (self.root / "tag.txt").write_bytes(PAIR.current.encode())
        (self.root / "readme.toml").write_bytes(
            b'schema=2\ndocument="README.md"\nbegin="<!-- BEGIN -->"\nend="<!-- END -->"\npayload="run.json"\nmanifest="manifest.json"\n'
            b'unit="ns"\nstatistic="median"\nrows=[{key="case",label="Case"}]\nseries=[{name="shared/current",label="Current",rows={case="shared/case"}}]\n'
            b'references=[{path="Cargo.toml",pattern=\'^version="(?P<value>[^"]+)"$\',source="version"},'
            b'{path="tag.txt",pattern=\'^(?P<value>v.*)$\',source="tag"}]\n[provenance.current]\n'
        )
        args = ["--root", str(self.root), "performance", "readme", "workflow.toml", "--current-release", PAIR.current, "--current-revision"]
        with redirect_stdout(io.StringIO()):
            assert main([*args, dict(evidence.sources)["current"].revision]) == 0
        assert b"Current" in (self.root / "README.md").read_bytes()
        assert self.log.read_bytes().count(b"shared measure") == 1

    def test_series_baseline_then_paired_release(self, resources, subtests, git_mutations_allowed, isolated_pytest):
        from research_repo_tools.performance_release import load_performance_release, load_preparation

        resources.enter_context(temporary_mapping(os.environ, {}))
        os.environ.pop("RRT_RELEASE_ACQUISITION", None)
        resources.enter_context(substitute("research_repo_tools.source_exports._git", original_git_query))
        checkout = self.root / "checkout with spaces"
        checkout.mkdir()
        self.log = checkout / "calls.log"
        owner = self.root / "explicit owner"

        git = partial(fixture_git_text, checkout)
        git("init", "--template=", "-b", "main")
        (checkout / ".gitignore").write_bytes(b"scratch/\ncalls.log\n")
        git("add", ".gitignore")
        git("commit", "-m", "Prior release without benchmark series")
        git("tag", "v1.0.0")
        published = {"v1.0.0": git("rev-parse", "HEAD")}
        draft = "v1.1.0"

        def provider(endpoint, **_) -> Any:
            if endpoint == "releases?per_page=100&page=1":
                rows: list[dict[str, object]] = [
                    {"id": i, "tag_name": tag, "draft": False, "prerelease": False, "published_at": "2026-01-01T00:00:00Z"}
                    for i, tag in enumerate(published, 1)
                ]
                if draft not in published:
                    rows.append({"id": len(rows) + 1, "tag_name": draft, "draft": True, "prerelease": False, "published_at": None})
                return rows
            if endpoint.startswith("releases/tags/"):
                tag = endpoint.removeprefix("releases/tags/")
                identifier = list(published).index(tag) + 1
                return {
                    "tag_name": tag,
                    "id": identifier,
                    "url": f"https://api.github.com/repos/example/library/releases/{identifier}",
                    "draft": False,
                    "prerelease": False,
                    "immutable": True,
                }
            tag = endpoint.removeprefix("git/ref/tags/")
            assert tag in published
            return {"ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": published[tag]}}

        resources.enter_context(substitute("research_repo_tools.release_validation.api", provider))
        declaration = plan(self.log, ("shared",), owner="local").document()
        series = {"id": "full-suite", "first-release": "v1.1.0", "workloads": {"shared": ["shared/case"]}}
        declaration.update({"benchmark-series": series, "outputs": ["README.md"]})
        measurement = checkout / "benchmark-series/full-suite.toml"
        measurement.parent.mkdir()
        for name, data in self.revisions["v1.1.0"].items():
            (checkout / name).write_bytes(data)
        measurement.write_bytes(tomli_w.dumps(declaration).encode())
        (checkout / "workflow.toml").write_bytes(
            b'schema=1\nrepository="example/library"\nmeasurement="benchmark-series/full-suite.toml"\nreport="report.toml"\npublication="readme.toml"\npreparation="scratch/prepared.json"\npayload="scratch/run.json"\nmanifest="scratch/evidence.json"\norder="version"\n'
        )
        (checkout / "report.toml").write_bytes(b'schema=2\ncurrent="docs/timings.md"\narchive="docs/history"\ntitle="Absolute timings"\n')
        (checkout / "README.md").write_bytes(b"<!-- BEGIN -->\nold\n<!-- END -->\n")
        (checkout / "release.txt").write_bytes(b"current=v1.1.0\n")
        (checkout / "readme.toml").write_bytes(
            b'schema=2\ndocument="README.md"\nbegin="<!-- BEGIN -->"\nend="<!-- END -->"\narchive="docs/history"\nmeasurement="benchmark-series/full-suite.toml"\n'
            b'unit="ns"\nstatistic="median"\nrows=[{key="case",label="Case"}]\nseries=[{name="shared/current",label="Current",rows={case="shared/case"}}]\n'
            b'references=[{path="Cargo.toml",pattern=\'^version="(?P<value>[^"]+)"$\',source="version"},'
            b'{path="release.txt",pattern=\'^current=(?P<value>.*)$\',source="tag"}]\n[provenance.current]\n'
        )
        args = ["--root", str(checkout), "performance"]
        workflow = load_performance_release(checkout, "workflow.toml")
        prepare = [*args, "prepare", "workflow.toml"]
        release = [*args, "release", "workflow.toml", "--owner", str(owner), "--progress", "none"]

        def rejection(command, reason):
            with redirect_stderr(io.StringIO()) as errors:
                assert main(command) != 0
            assert reason in errors.getvalue()

        history_page = provider("releases?per_page=100&page=1")
        with substitute("research_repo_tools.release_validation.api", returns(history_page * 2)):
            rejection(prepare, "changed during pagination")
        drafts = [{**history_page[0], "draft": True, "id": i} for i in range(1, 101)]
        with substitute("research_repo_tools.release_validation.api", scripted([drafts, OSError("second page unavailable")])):
            rejection(prepare, "second page unavailable")
        unknown = {**series, "workloads": {"shared": ["shared/case", "shared/missing"]}}
        measurement.write_bytes(tomli_w.dumps({**declaration, "benchmark-series": unknown}).encode())
        assert main(prepare) == 0
        rejection(release, "series workload inventory differs")
        assert b"shared measure" not in self.log.read_bytes()
        assert not owner.exists()
        measurement.write_bytes(tomli_w.dumps(declaration).encode())
        rejection(release, "stale preparation")
        assert main(prepare) == 0
        direct = [
            *args,
            "measure",
            workflow.measurement,
            "--repository",
            workflow.repository,
            "--order",
            "version",
            "--payload",
            "scratch/raw",
            "--manifest",
            "scratch/meta",
        ]
        rejection(direct, "performance release --owner")
        record = load_preparation(checkout, workflow)
        assert record.pair.baseline is None
        checkpoint = checkout / "scratch" / "previous-session"
        checkpoint.mkdir(parents=True)
        saved = checkpoint / "header.json"
        saved.write_bytes(b'{"session":"previous"}\n')
        rejection([*release, "--checkpoint", "scratch/previous-session"], "resume the original acquisition with --resume")
        assert saved.read_bytes() == b'{"session":"previous"}\n'
        assert not owner.exists()
        assert b"shared measure" not in self.log.read_bytes()
        assert main(release) == 0
        raw = (owner / "run.json").read_bytes(), (owner / "evidence.json").read_bytes()
        policy = parse_candidate_policy((owner / "policy.json").read_bytes())
        assert policy.series_history is not None
        assert policy.series_history.releases == (("v1.0.0", 1, published["v1.0.0"], None),)
        report = (checkout / "docs/timings.md").read_bytes()
        assert b"full-suite" in report
        assert b"Baseline / current" not in report
        assert b"shared/case" in report
        assert self.log.read_bytes().count(b"shared measure") == 1
        native = NATIVE_POLICY

        def verify(storage, selected, expected=None, read=provider):
            return verify_candidate_release(
                checkout,
                parse_evidence((storage / "run.json").read_bytes(), (storage / "evidence.json").read_bytes()),
                selected,
                native,
                read,
                expected=expected,
                acquisition_sha256=(storage / "acquisition.sha256").read_text(encoding="ascii").strip(),
                publication_receipt=(storage / "publication.json").read_bytes(),
                publication_sha256=(storage / "publication.sha256").read_text(encoding="ascii").strip(),
            )

        native_check = resources.enter_context(substitute("research_repo_tools.candidate_reuse.verify_release_evidence", Recorder(returns(b"{}"))))

        with substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("recovery must not reacquire"))):
            assert main([*args, "capture", "workflow.toml", "--owner", str(owner), "--promote"]) == 0
            assert main([*args, "readme", "workflow.toml"]) == 0
            readme = (checkout / "README.md").read_bytes()
            assert b"Current" in readme
            assert b"Complete run evidence" in readme
            assert main([*args, "readme", "workflow.toml", "--check"]) == 0
            commit_fixture_tree(checkout, "Prepared series baseline and absolute reports")
            policy = replace(policy, commit=git("rev-parse", "HEAD"))
            accepted = verify(owner, policy)
            history_reads = 0

            def edit_during_final_history(endpoint):
                nonlocal history_reads
                if endpoint == "releases?per_page=100&page=1":
                    history_reads += 1
                    if history_reads == 2:
                        (checkout / "README.md").write_bytes(readme + b"Edited during approval\n")
                return provider(endpoint)

            with pytest.raises(ValueError, match="original source changed after capture"):
                verify(owner, policy, accepted, read=edit_during_final_history)
            (checkout / "README.md").write_bytes(readme)
            published["v1.0.0"] = policy.commit
            with pytest.raises(ValueError, match="series identity|history changed"):
                verify(owner, policy, accepted)
            published["v1.0.0"] = git("rev-parse", "v1.0.0")
            (owner / "final-policy.json").write_bytes(serialize_candidate_policy(policy))
            (owner / "acceptance.json").write_bytes(accepted)
            publish_publication(plan_candidate_archive(owner, "run.json", "evidence.json", "final-policy.json", "acceptance.json", "benchmark.tar.gz"))
            assert serialize_evidence(verify_candidate_archive(owner / "benchmark.tar.gz", policy, accepted)) == raw
            self._verify_candidate_attachment_commands(owner, policy)

        def publish_and_reverify(storage, selected, original):
            archived = storage / "benchmark.tar.gz"
            archive_bytes = archived.read_bytes()
            git("tag", selected.tag)
            published[selected.tag] = selected.commit
            with substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("approval must not reacquire"))):
                assert verify(storage, selected, original) == original
                assert native_check.calls[-1].kwargs["expected"] == deterministic_json({})
                with substitute("research_repo_tools.release_interfaces.api", provider):
                    command = [
                        "--root",
                        str(storage),
                        "release",
                        "evidence",
                        "candidate",
                        "native.toml",
                        "--checkout",
                        str(checkout),
                        "--policy",
                        "final-policy.json",
                        "--acceptance",
                        "acceptance.json",
                        "--payload",
                        "run.json",
                        "--manifest",
                        "evidence.json",
                        "--acquisition-sha256",
                        (storage / "acquisition.sha256").read_text(encoding="ascii").strip(),
                        "--publication-receipt",
                        "publication.json",
                        "--publication-sha256",
                        (storage / "publication.sha256").read_text(encoding="ascii").strip(),
                        "--output",
                        "published.json",
                    ]
                    assert main(command) == 0
                    assert (storage / "published.json").read_bytes() == original
                publish_publication(plan_candidate_archive(storage, "run.json", "evidence.json", "final-policy.json", "published.json", archived.name))
                assert archived.read_bytes() == archive_bytes
                with substitute("research_repo_tools.candidate_reuse.verify_release_evidence", Recorder(returns(b'{"attempt":2}'))) as renewed_native:
                    renewed = json.loads(verify(storage, selected))
                    assert renewed_native.calls[-1].kwargs["expected"] is None
                    assert renewed == {**json.loads(original), "native": {"attempt": 2}}
                with temporary_mapping(published, {selected.tag: published["v1.0.0"]}), pytest.raises(ValueError, match="history changed"):
                    verify(storage, selected, original)
                with temporary_mapping(published, {"v0.9.0": published["v1.0.0"]}), pytest.raises(ValueError, match="history changed"):
                    verify(storage, selected, original)

        publish_and_reverify(owner, policy, accepted)
        for fields, reason in (({"id": 99}, "invalid tag or identity"), ({"immutable": False}, "immutable stable release")):

            def inconsistent_release(endpoint):
                data = provider(endpoint)
                return {**data, **fields} if endpoint.startswith("releases/tags/") else data

            with subtests.test(fields=fields), pytest.raises(ValueError, match=reason):
                verify(owner, policy, accepted, read=inconsistent_release)
        rejection(prepare, "newer than published stable history")
        draft = "v1.2.0"
        (checkout / "Cargo.toml").write_bytes(b'[package]\nname="fixture"\nversion="1.2.0"\n')
        rejection(prepare, "existing compatible predecessor requires a paired schedule")
        declaration.update(schema=6, schedule={"order": "sequential", "trials": 1})
        measurement.write_bytes(tomli_w.dumps(declaration).encode())
        assert main(prepare) == 0
        assert load_preparation(checkout, workflow).identities["baseline"] == ("v1.1.0", published["v1.1.0"])
        # New version has distinct scratch and owner storage; leave the first raw samples intact.
        next_workflow = checkout / "next.toml"
        next_workflow.write_bytes((checkout / "workflow.toml").read_bytes().replace(b"scratch/", b"scratch/next/"))
        from research_repo_tools.release_backup import handoff_directory

        next_owner = handoff_directory(checkout, "example/library", draft) / "acquisition"
        assert main([*args, "prepare", "next.toml", "--release-intent"]) == 0
        assert main([*args, "release", "next.toml", "--release-intent", "--progress", "none"]) == 0
        isolated_pytest(
            isolated_retained_acquisition,
            cwd=checkout,
            env={
                "REPOSITORY": workflow.repository,
                "RELEASE_TAG": draft,
                "ACQUISITION_DIGEST": (next_owner / "acquisition.sha256").read_text(encoding="ascii").strip(),
            },
            timeout=60,
        )
        with substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("capture remeasured"))):
            rejection([*args, "capture", "next.toml"], "capture requires --release-intent or an explicit --owner")
            with temporary_mapping(os.environ, {"RRT_RELEASE_ACQUISITION": "relative-owner"}):
                rejection([*args, "capture", "next.toml", "--release-intent"], "must identify the original absolute acquisition directory")
            assert main([*args, "capture", "next.toml", "--release-intent"]) == 0
            # Recover an intact older explicit owner using the same override as release acceptance.
            moved = self.root / "retained owner with spaces"
            next_owner.rename(moved)
            with temporary_mapping(os.environ, {"RRT_RELEASE_ACQUISITION": str(moved)}):
                assert main([*args, "capture", "next.toml", "--release-intent", "--promote"]) == 0
            moved.rename(next_owner)
        assert self.log.read_bytes().count(b"shared measure") == 3
        assert ((owner / "run.json").read_bytes(), (owner / "evidence.json").read_bytes()) == raw
        for field, value in (("id", "renamed"), ("workloads", {"shared": ["shared/changed"]})):
            damaged = {**declaration, "benchmark-series": {**series, field: value}}
            measurement.write_bytes(tomli_w.dumps(damaged).encode())
            rejection(prepare, "stable declaration path" if field == "id" else "workload contract changed")
        measurement.write_bytes(tomli_w.dumps(declaration).encode())
        commit_fixture_tree(checkout, "Prepared paired successor")
        successor = replace(parse_candidate_policy((next_owner / "policy.json").read_bytes()), commit=git("rev-parse", "HEAD"))
        successor_acceptance = verify(next_owner, successor)
        (next_owner / "final-policy.json").write_bytes(serialize_candidate_policy(successor))
        (next_owner / "acceptance.json").write_bytes(successor_acceptance)
        (next_owner / "native.toml").write_bytes((owner / "native.toml").read_bytes())
        publish_publication(plan_candidate_archive(next_owner, "run.json", "evidence.json", "final-policy.json", "acceptance.json", "benchmark.tar.gz"))
        publish_and_reverify(next_owner, successor, successor_acceptance)
        with temporary_mapping(published, {policy.tag: successor.commit}), pytest.raises(ValueError, match="history changed"):
            verify(next_owner, successor, successor_acceptance)
        assert self.log.read_bytes().count(b"shared measure") == 3

        # A later release on the same series can explicitly decline the historical run.
        draft = "v1.3.0"
        (checkout / "Cargo.toml").write_bytes(b'[package]\nname="fixture"\nversion="1.3.0"\n')
        (checkout / "release.txt").write_bytes(b"current=v1.3.0\n")
        current = {**declaration, "schema": 5, "history-policy": "current-only"}
        del current["schedule"]
        measurement.write_bytes(tomli_w.dumps(current).encode())
        (checkout / "absolute.toml").write_bytes((checkout / "workflow.toml").read_bytes().replace(b"scratch/", b"scratch/absolute/"))
        retained = snapshot(checkout / "docs/history/runs")
        final = handoff_directory(checkout, "example/library", draft) / "acquisition"
        assert main([*args, "prepare", "absolute.toml", "--release-intent"]) == 0
        assert main([*args, "release", "absolute.toml", "--release-intent", "--progress", "none"]) == 0
        assert self.log.read_bytes().count(b"shared measure") == 4
        with substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("unexpected historical measurement"))):
            assert main([*args, "capture", "absolute.toml", "--release-intent", "--promote"]) == 0
            assert main([*args, "readme", "absolute.toml"]) == 0
            assert main([*args, "readme", "absolute.toml", "--check"]) == 0
            for name in ("docs/timings.md", "README.md"):
                assert b"Historical comparison was not requested" in (checkout / name).read_bytes()
            assert retained.items() <= snapshot(checkout / "docs/history/runs").items()
            commit_fixture_tree(checkout, "Current measurements only")
            latest = replace(parse_candidate_policy((final / "policy.json").read_bytes()), commit=git("rev-parse", "HEAD"))
            assert latest.current_only and not latest.first_release
            assert latest.series_history is not None and latest.series_history.predecessor == (successor.tag, successor.commit)
            acceptance = verify(final, latest)
            (final / "final-policy.json").write_bytes(serialize_candidate_policy(latest))
            (final / "acceptance.json").write_bytes(acceptance)
            (final / "native.toml").write_bytes((owner / "native.toml").read_bytes())
            publish_publication(plan_candidate_archive(final, "run.json", "evidence.json", "final-policy.json", "acceptance.json", "benchmark.tar.gz"))
            publish_and_reverify(final, latest, acceptance)

    def _verify_candidate_attachment_commands(self, owner: Path, policy: CandidatePolicy) -> None:
        from research_repo_tools.criterion import Estimate, Sample
        from research_repo_tools.evidence import Provenance
        from research_repo_tools.release_assets import GitHubRelease, ReleaseTarget, package_baseline, serialize_release_target

        assert policy.commit is not None
        target = ReleaseTarget(policy.repository, policy.tag, 42, policy.commit)
        (owner / "target.json").write_bytes(serialize_release_target(target))
        archive = owner / "benchmark.tar.gz"
        expected = archive.read_bytes()
        digest = hashlib.sha256(expected).hexdigest()
        transferred: list[tuple[str, int, int, str | None]] = []
        downloaded = expected
        published = False

        def release(*args, **kwargs):
            return GitHubRelease(
                policy.repository,
                policy.tag,
                42,
                not published,
                published,
                False,
                tuple(transferred),
                asset_states=tuple((identifier, "uploaded") for _, identifier, _, _ in transferred),
            )

        def upload(root, arguments):
            assert arguments[2] == "POST"
            assert "/releases/42/assets?name=benchmark.tar.gz" in arguments[3]
            assert Path(arguments[-1]).read_bytes() == expected
            assert transferred == []
            transferred.append(("benchmark.tar.gz", 121, len(expected), digest))
            return b"{}"

        def download(root, repository, identifier, limit):
            assert (repository, identifier) == (policy.repository, 121)
            return downloaded

        args = ["--root", str(owner), "release", "evidence", "archive"]
        assertions = ["--policy", "final-policy.json", "--acceptance", "acceptance.json", "--target", "target.json"]
        with redirect_stdout(io.StringIO()) as output:
            assert main([*args, "inspect", *assertions[:4], "--archive", archive.name]) == 0
            assert json.loads(output.getvalue())["run"] == policy.identity
        package_baseline(Sample((("case", Estimate(3.0)),)), Provenance("a" * 40, context=(("release", "v1.0.0"),)), owner / "historical.tar.gz")
        with redirect_stdout(io.StringIO()) as output:
            assert main([*args, "inspect", "--tag", "v1.0.0", "--archive", "historical.tar.gz"]) == 0
            assert json.loads(output.getvalue()) == {"format": "baseline", "tag": "v1.0.0", "revision": "a" * 40, "benchmarks": 1}
        attach = [*args, "attach", *assertions, "--archive", archive.name, "--output", "attachment.json", "--approve"]
        verify = [*args, "verify-attachment", *assertions, "--expected", "attachment.json"]
        (owner / "native.toml").write_bytes(
            b'schema=1\nrepository="example/library"\npackage="fixture"\nworkflow=".github/workflows/ci.yml"\nworkflow-name="CI"\n'
            b'artifact-prefix="evidence"\nguarantee="signed-source"\njobs=[{name="native",steps=["Checks"]}]\n[signing-job]\nname="sign"\nsteps=["Sign"]\n'
        )
        approval = [
            *args[:-1],
            "candidate",
            "native.toml",
            *assertions,
            "--attachment",
            "attachment.json",
            "--checkout",
            str(self.root),
            "--payload",
            "run.json",
            "--manifest",
            "evidence.json",
            "--acquisition-sha256",
            acquisition_assertion_digest(policy),
            "--output",
            "approval.json",
        ]
        frozen_acceptance = (owner / "acceptance.json").read_bytes()

        def verified(*args, retain=None, **kwargs):
            # This fixture isolates attachment approval. Keep the real retention
            # transaction and its attachment callback around the frozen verifier.
            if retain is not None:
                retain(frozen_acceptance, lambda: None)
            return frozen_acceptance

        with (
            substitute("research_repo_tools.release_assets._release_by_id", release),
            substitute("research_repo_tools.release_assets._remote_commit", returns(policy.commit)),
            substitute("research_repo_tools.release_assets._gh", Recorder(upload)) as post,
            substitute("research_repo_tools.release_assets._download", download),
            substitute("research_repo_tools.candidate_attachment._download", download),
            substitute("research_repo_tools.release_interfaces._checkout", returns(None)),
            substitute("research_repo_tools.release_assets.require_release_checkout", returns(None)),
            substitute("research_repo_tools.candidate_reuse._verify_candidate_release", Recorder(verified)) as acceptance_check,
        ):
            assert main(attach) == 0
            assert main(verify) == 0
            receipt = (owner / "attachment.json").read_bytes()
            assert json.loads(receipt)["asset"]["id"] == 121
            assert main(attach) == 0
            assert len(post.calls) == 1
            assert main(approval) == 0
            assert acceptance_check.calls[-1].kwargs["expected"] == frozen_acceptance
            if policy.series_history is not None:
                published = True
                assert main(verify) == 0
                assert main(approval) == 0
                assert len(post.calls) == 1
            downloaded = expected + b"changed"
            assert main(verify) != 0
            downloaded = expected
            transferred[0] = ("benchmark.tar.gz", 999, len(expected), digest)
            assert main(verify) != 0
            assert main(approval) != 0
            assert (owner / "approval.json").read_bytes() == frozen_acceptance
            assert (owner / "attachment.json").read_bytes() == receipt

    def _cli_checkpoint_offline_promotion_and_readme_retry(self, *, scheduled=False) -> None:
        self.log = self.root / "calls-🧪.log"
        selected = self.dependency_plan(names=("shared", "new", "removed"), mode="common")
        if scheduled:
            selected = replace(selected, schedule=TrialSchedule())
        for name, data in self.revisions["v1.1.0"].items():
            (self.root / name).write_bytes(data)
        (self.root / "target").mkdir()
        configuration = {"schema": selected.schema, "suites": selected.document()["suites"]}
        if scheduled:
            configuration["schedule"] = {"order": "alternating", "trials": 2}
        (self.root / "measurement.toml").write_bytes(tomli_w.dumps(configuration).encode())
        assert load_measurement(self.root, "measurement.toml") == selected
        args = ["--root", str(self.root), "performance"]
        acquisition = [
            *args,
            "measure",
            "measurement.toml",
            "v1.1.0",
            "v1.0.0",
            "--payload",
            "target/run.json",
            "--manifest",
            "target/evidence.json",
            "--checkpoint",
            "target/checkpoint",
            "--progress",
            "json",
        ]
        events = io.StringIO()
        with substitute("sys.stderr", events):
            assert main(acquisition) == 0
        status = [json.loads(line) for line in events.getvalue().splitlines()]
        assert "compilation" in {item["state"] for item in status}
        assert "checkpoint" in {item["state"] for item in status}
        assert any(item["compatible_eta_seconds"] is not None and item["compatible_eta_seconds"] > 0 for item in status)
        budget = next(item for item in status if item["event"] == "budget")
        inventory = {(item["suite"], item["phase"]): item for item in budget["inventory"]}
        assert inventory[("new", "baseline")]["total"] == 0
        assert inventory[("new", "current")]["total"] == 1
        assert sum(item["remaining"] for item in budget["inventory"]) == budget["remaining"]
        assert all(item["remaining"] == 0 for item in status[-1]["inventory"])
        checkpoint = self.root / "target/checkpoint"
        accepted_units = {path.name: path.read_bytes() for path in checkpoint.glob("unit-*.json")}
        measured = [line for line in self.log.read_text().splitlines() if " measure " in line]
        with substitute("sys.stderr", io.StringIO()):
            assert main([*acquisition, "--resume"]) == 0
        assert {path.name: path.read_bytes() for path in checkpoint.glob("unit-*.json")} == accepted_units
        assert [line for line in self.log.read_text().splitlines() if " measure " in line] == measured
        (self.root / "report.toml").write_bytes(
            b'schema=2\ncurrent="target/current.md"\narchive="target/history"\ntitle="Fixture"\nmeasurement="measurement.toml"\nrelease=true\n'
        )
        with substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("retry must not acquire"))):
            assert main([*args, "promote", "report.toml", "--payload", "target/run.json", "--manifest", "target/evidence.json"]) == 0
            assert main([*args, "promote", "report.toml"]) == 0
        (self.root / "README.md").write_bytes(b"head\r\n<!-- BEGIN -->\r\nold\r\n<!-- END -->\r\ntail\r\n")
        (self.root / "releases.txt").write_bytes(b"current=v1.1.0\nprevious=v1.0.0\n")
        publication = "\n".join(
            [
                "schema=2",
                'document="README.md"',
                'begin="<!-- BEGIN -->"',
                'end="<!-- END -->"',
                'archive="target/history"',
                'measurement="measurement.toml"',
                "release=true",
                'unit="ns"',
                'statistic="median"',
                'rows=[{key="case", label="Case"}]',
                'series=[{name="shared/baseline",label="Before",label-version="dependency.demo",rows={case="shared/case"}}, {name="shared/current",label="After",label-version="release",rows={case="shared/case"}}]',
                'comparisons=[{numerator="shared/baseline",denominator="shared/current"}]',
                'references=[{path="Cargo.toml",pattern=\'^version="(?P<value>[^"]+)"$\',source="version"},{path="releases.txt",pattern=\'^current=(?P<value>.*)$\',source="tag"},{path="releases.txt",pattern=\'^previous=(?P<value>.*)$\',source="previous-tag"}]',
                "[provenance.baseline]",
                'release="v1.0.0"',
                'revision="' + "a" * 40 + '"',
                "[provenance.current]",
                'release="v1.1.0"',
                'revision="' + "b" * 40 + '"',
            ]
        )
        if scheduled:
            publication = 'trial=2\ncsv="target/selected.csv"\n' + publication
        (self.root / "publication.toml").write_text(publication + "\n", encoding="utf-8", newline="\n")
        with substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("README retry must not acquire"))):
            assert main([*args, "publish", "publication.toml"]) == 0
            assert main([*args, "publish", "publication.toml"]) == 0
        before = (self.root / "README.md").read_bytes()
        assert before.startswith(b"head\r\n")
        assert before.endswith(b"tail\r\n")
        assert b"Before 1.1.0" in before
        assert b"After v1.1.0" in before
        if scheduled:
            assert b"Trial 2" in before
            evidence = parse_evidence((self.root / "target/run.json").read_bytes(), (self.root / "target/evidence.json").read_bytes())
            assert f"Complete run: `{run_identity(evidence)}`".encode() in before
            assert b"Selected trial run (CSV/plot identity)" in before
            assert f"`{run_identity(select_trial(evidence, 2))}`".encode() in before
            records = list(csv.DictReader(io.StringIO((self.root / "target/selected.csv").read_bytes().decode())))
            assert len(records) == 2
            assert {row["run_id"] for row in records} == {run_identity(select_trial(evidence, 2))}
            assert records[0]["version"] == "1.1.0" and records[0]["revision"] == records[0]["source_sha256"] == ""
            assert records[1]["revision"] == "b" * 40
        (self.root / "input-shared.json").write_bytes(b"changed")
        assert main([*args, "publish", "publication.toml"]) != 0
        assert (self.root / "README.md").read_bytes() == before

    def test_retained_policy_common_harness_and_series_are_validated(self, subtests) -> None:
        selected = plan(self.log, ("shared",))
        evidence = measure_pair(self.root, selected, PAIR, progress=self.quiet)
        raw = json.loads(evidence.payload)
        source = raw["units"][0]["availability"]["current"]["source"]
        assert type(source["dirty"]) is bool
        source["dirty"] = int(source["dirty"])
        with pytest.raises(ValueError, match="availability differs"):
            parse_suite_run(replace(evidence, payload=deterministic_json(raw)))
        for field, value in (("sampling-policy", "{}"), ("original-source-sha256", "invalid")):
            raw = json.loads(evidence.payload)
            raw["units"][0]["observations"]["current"]["source"]["context"][field] = value
            with subtests.test(field=field), pytest.raises(ValueError):
                parse_suite_run(replace(evidence, payload=deterministic_json(raw)))
        raw = json.loads(evidence.payload)
        raw["units"][0]["observations"]["current"]["source"]["harness_sha256"] = "f" * 64
        with pytest.raises(ValueError, match="common suite provenance"):
            parse_suite_run(replace(evidence, payload=deterministic_json(raw)))
        first = selected.suites[0]
        empty = replace(first, measurement=replace(first.measurement, series=(DiscoveredSeries("missing", "current", ("missing/*",)),)))
        self.log.write_bytes(b"")
        with pytest.raises(ValueError):
            measure_pair(self.root, SuiteMeasurementPlan((empty,)), PAIR, progress=self.quiet)
        assert " measure " not in self.log.read_text()
        assert " gate " not in self.log.read_text()
        raw = json.loads(evidence.payload)
        raw["declaration"]["suites"][0]["measurement"]["series"][0]["select"]["include"] = ["missing/*"]
        for phase in ("baseline", "current"):
            raw["units"][0]["observations"][phase]["source"]["context"]["measurement-declaration"] = json.dumps(
                raw["declaration"]["suites"][0]["measurement"], ensure_ascii=False, sort_keys=True
            )
        with pytest.raises(ValueError):
            parse_suite_run(replace(evidence, payload=deterministic_json(raw)))

    def test_partial_successful_child_and_environment_change_reject_resume(self) -> None:
        selected = plan(self.log, ("shared", "later"))
        checkpoint = self.root / "checkpoint"
        events = []

        def partial(command, args=(), **kwargs):
            result = run_command_live(command, args, **kwargs)
            if args[1:3] == ("later", "measure") and (kwargs["cwd"] / "revision").read_bytes() == b"new":
                (kwargs["cwd"] / "target/criterion/later/new/sample.json").write_bytes(b"{")
            return result

        with substitute("research_repo_tools.common_measurement.run_command_live", partial), pytest.raises(ValueError):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, progress=ProgressReporter(mode="none", observer=events.append))
        assert events[-1]["event"] == "failed"
        assert events[-1]["phase"] == "current"
        assert events[-1]["remaining"] == 1
        original = (checkpoint / "unit-shared.json").read_bytes()
        with temporary_mapping(os.environ, {"RRT_CHECKPOINT_FIXTURE": "changed"}), pytest.raises(ValueError, match="environment-sha256"):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        assert (checkpoint / "unit-shared.json").read_bytes() == original
        with (
            substitute("research_repo_tools.source_exports._git", git_model({"v0.1.0": sources((), "unused"), **self.revisions})),
            pytest.raises(ValueError, match="identity changed"),
        ):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        assert (checkpoint / "unit-shared.json").read_bytes() == original

    def test_explicit_inventory_compatibility_is_preserved(self) -> None:
        first = plan(self.log, ("shared",), mode="independent").suites[0]
        policy = first.measurement.baseline.policy
        assert isinstance(policy, DiscoveryPolicy)
        policy = replace(policy, discovery=replace(policy.discovery, suites=(replace(policy.discovery.suites[0], name="alternate-list"),)))
        measured = replace(first.measurement, baseline=replace(first.measurement.baseline, policy=policy))
        ordinary = SuiteMeasurementPlan((replace(first, measurement=measured),))
        evidence = measure_pair(self.root, ordinary, PAIR, progress=self.quiet)
        assert comparison_incompatibilities(evidence, ("baseline", "shared/case"), ("current", "shared/case")) == ()
        strict = SuiteMeasurementPlan(
            (
                replace(
                    first,
                    measurement=replace(
                        measured, measurement=replace(measured.measurement, compatible=(*measured.measurement.compatible, "context.discovery-inventory"))
                    ),
                ),
            )
        )
        evidence = measure_pair(self.root, strict, PAIR, progress=self.quiet)
        assert any(
            "context.discovery-inventory" in reason
            for reason in comparison_incompatibilities(evidence, ("baseline", "shared/case"), ("current", "shared/case"))
        )

    def test_different_size_or_compilation_flags_are_absolute_only(self, subtests) -> None:
        first = plan(self.log, ("shared",)).suites[0]
        for boundary in ("measurement", "compilation"):
            with subtests.test(boundary=boundary):
                if boundary == "measurement":
                    measured = replace(first.measurement, current=replace(first.measurement.current, command=(*first.measurement.current.command, "--size=5")))
                    suite = replace(first, measurement=measured)
                else:
                    compilation = dict(first.compilation)
                    compilation["current"] = (*compilation["current"], "--features=other")
                    suite = replace(first, compilation=tuple(compilation.items()))
                selected = SuiteMeasurementPlan((suite,))
                events = []
                evidence = measure_pair(self.root, selected, PAIR, progress=ProgressReporter(mode="none", observer=events.append))
                accepted = [event for event in events if event["event"] == "validated"]
                assert accepted[0]["remaining"] == 1
                assert accepted[0]["unknown_cases"] == 1
                assert accepted[0]["eta_seconds"] is None
                inventory = {item["phase"]: item for item in accepted[0]["inventory"]}
                assert inventory["baseline"]["completed"] == 1
                assert inventory["current"]["remaining"] == 1
                assert len(parse_suite_run(evidence).observations) == 2
                reasons = comparison_incompatibilities(evidence, ("baseline", "shared/case"), ("current", "shared/case"))
                assert any("command" in reason for reason in reasons)
                with pytest.raises(ValueError, match="ineligible"):
                    validate_run_policy(evidence, selected, release=True)

    def test_working_tree_availability_uses_original_package_version(self) -> None:
        original = self.revisions["v1.1.0"]
        for name, data in original.items():
            (self.root / name).write_bytes(data)
        (self.root / "revision").write_bytes(b"working")
        manifest = self.root / "Cargo.toml"
        manifest.write_bytes(original["Cargo.toml"].replace(b"1.1.0", b"1.2.0"))
        selected = plan(self.log, ("new",))
        with substitute("research_repo_tools.source_exports.select_files", returns(tuple(sorted(original)))):
            with pytest.raises(ValueError, match="original package version"):
                measure_pair(self.root, selected, PAIR, working_tree=True, progress=self.quiet)
            assert not self.log.exists()
            manifest.write_bytes(original["Cargo.toml"])
            evidence = measure_pair(self.root, selected, PAIR, working_tree=True, progress=self.quiet)
        assert [(name, phase) for name, phase, _, _ in parse_suite_run(evidence).observations] == [("new", "current")]
        current = dict(dict(evidence.sources)["current"].context)
        assert current["mode"] == "working-tree"
        assert json.loads(current["source-export"])["dirty"]
        assert "new measure working" in self.log.read_text().splitlines()

    def test_complete_plan_progress_accepts_each_phase(self) -> None:
        selected = plan(self.log, ("shared",)).suites[0].measurement
        events = []
        evidence = measure_pair(self.root, selected, PAIR, progress=ProgressReporter(mode="none", observer=events.append))
        accepted = [event for event in events if event["event"] == "validated"]
        assert [(event["phase"], event["completed"], event["remaining"]) for event in accepted] == [("baseline", 1, 1), ("current", 2, 0)]
        assert accepted[0]["eta_seconds"] is None
        run = validate_run_policy(evidence, selected)
        assert len(run.phases) == 2

    def test_retention_allows_historical_path_changes_but_protects_inputs(self) -> None:
        revisions = {tag: dict(files) for tag, files in self.revisions.items()}
        revisions["v1.0.0"].update({"legacy": b"former file", "Case.txt": b"old casing"})
        revisions["v1.1.0"].update({"legacy/item": b"new file", "case.txt": b"new casing"})
        for name, data in revisions["v1.1.0"].items():
            destination = self.root / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        (self.root / "measurement.toml").write_bytes(b"fixture declaration")
        selected = plan(self.log, ("shared",))
        with (
            substitute("research_repo_tools.source_exports._git", git_model(revisions)),
            substitute("research_repo_tools.performance_acquisition.load_measurement", returns(selected)),
        ):
            measure_and_retain(self.root, "measurement.toml", PAIR, payload="target/run.json", manifest="target/evidence.json", progress=self.quiet)
            retained = parse_evidence((self.root / "target/run.json").read_bytes(), (self.root / "target/evidence.json").read_bytes())
            assert len(parse_suite_run(retained).observations) == 2
            with (
                substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("path rejection must precede native commands"))),
                pytest.raises(ValueError, match="duplicate target paths"),
            ):
                measure_and_retain(self.root, "measurement.toml", PAIR, payload="case.txt", manifest="target/rejected.json", progress=self.quiet)
        assert (self.root / "case.txt").read_bytes() == b"new casing"
        assert (self.root / "legacy/item").read_bytes() == b"new file"
        assert not (self.root / "target/rejected.json").exists()

    def test_suite_run_copies_derive_observations_from_immutable_units(self):
        evidence = measure_pair(self.root, plan(self.log), PAIR, progress=self.quiet)
        original = serialize_evidence(evidence)
        run = parse_suite_run(evidence)
        units = run.units
        observations = run.observations
        # A JSON object's insertion order must never dictate phase order.
        units[0]["observations"] = dict(reversed(units[0]["observations"].items()))
        rebuilt = SuiteRun(run.plan, units, observations, mode=run.mode)
        assert replace(rebuilt) == run
        assert [(name, phase) for name, phase, _, _ in observations] == [
            ("shared", "baseline"),
            ("shared", "current"),
            ("new", "current"),
            ("removed", "baseline"),
        ]
        units[0]["observations"].clear()
        run.units[0]["availability"].clear()
        assert rebuilt.units == run.units == tuple(json.loads(evidence.payload)["units"])
        assert rebuilt.observations == observations
        with pytest.raises(ValueError, match="release mode"):
            replace(run, mode=SuiteRunMode.FIRST_RELEASE)
        with pytest.raises(ValueError, match="authoritative units"):
            SuiteRun(run.plan, run.units, observations[1:])
        with pytest.raises(ValueError, match="suite unit inventory/order differs"):
            replace(run, units=tuple(reversed(run.units)))
        with pytest.raises(ValueError, match="available sides"):
            SuiteRun(run.plan, units, observations)
        assert serialize_evidence(evidence) == original
        assert parse_suite_run(evidence) == run

    def test_missing_observation_fields_raise_domain_errors(self, subtests) -> None:
        evidence = measure_pair(self.root, plan(self.log, ("shared",)), PAIR, progress=self.quiet)
        for field in ("host", "command", "gate-command", "environment", "source-inventory", "harness-inventory", "original-source-inventory"):
            raw = json.loads(evidence.payload)
            del raw["units"][0]["observations"]["current"]["source"]["context"][field]
            with subtests.test(field=field), pytest.raises(ValueError, match=f"missing {field}"):
                parse_suite_run(replace(evidence, payload=deterministic_json(raw)))

    def test_envelope_modes_agree_with_original_receipts_including_absent_sides(self, subtests) -> None:
        evidence = measure_pair(self.root, plan(self.log, ("new",)), PAIR, progress=self.quiet)
        run = parse_suite_run(evidence)
        assert {phase for _, phase, _, _ in run.observations} == {"current"}
        suite, _, sample, source = run.observations[0]
        workload = sample.policy.expected[0]
        assert run.observation("current", workload) == (suite, sample, source)
        with pytest.raises(ValueError, match="observation is unavailable or ambiguous: baseline/"):
            run.observation("baseline", workload)
        with pytest.raises(ValueError, match="release mode"):
            replace(run, mode=SuiteRunMode.FIRST_RELEASE)
        changed = run.units
        changed[0]["availability"]["baseline"]["release"] = "v0.9.0"
        with pytest.raises(ValueError, match="availability differs"):
            replace(run, units=changed)
        assert replace(run) == run
        for phase in ("baseline", "current"):
            sources = dict(evidence.sources)
            sources[phase] = replace(sources[phase], source_sha256="0" * 64)
            with subtests.test(phase=phase, mismatched="digest"), pytest.raises(ValueError, match="source identity differs"):
                parse_suite_run(replace(evidence, sources=tuple(sources.items())))
            for mode in (None, "working-tree"):
                sources = dict(evidence.sources)
                context = dict(sources[phase].context)
                if mode is None:
                    del context["mode"]
                else:
                    context["mode"] = mode
                sources[phase] = replace(sources[phase], context=tuple(context.items()))
                with subtests.test(phase=phase, mode=mode), pytest.raises(ValueError, match="source mode"):
                    parse_suite_run(replace(evidence, sources=tuple(sources.items())))

    def test_unavailable_csv_provenance_does_not_depend_on_row_order(self) -> None:
        evidence = measure_pair(self.root, plan(self.log, ("shared",)), PAIR, progress=self.quiet)
        rows = (RunRow("present", "Present"), RunRow("absent", "Absent"))
        layout = RunLayout(
            (SeriesSelection("shared/current", "Current", (("present", "shared/case"),)),),
            rows,
            "median",
            "ns",
            missing="unavailable",
        )
        first = {row["row"]: row for row in csv.DictReader(io.StringIO(serialize_run_csv(evidence, layout).decode()))}
        second = {row["row"]: row for row in csv.DictReader(io.StringIO(serialize_run_csv(evidence, replace(layout, rows=tuple(reversed(rows)))).decode()))}
        assert first == second
        assert first["absent"]["source_sha256"] == dict(evidence.sources)["current"].source_sha256
        assert first["absent"]["harness_sha256"] == ""
        assert first["present"]["status"] == "available"

    def test_working_tree_table_retains_observation_provenance(self) -> None:
        original_sources = self.revisions["v1.1.0"]
        for name, data in original_sources.items():
            (self.root / name).write_bytes(data)
        with substitute("research_repo_tools.source_exports.select_files", returns(tuple(sorted(original_sources)))):
            evidence = measure_pair(self.root, plan(self.log, ("shared",)), PAIR, working_tree=True, progress=self.quiet)
        original = serialize_evidence(evidence)
        layout = RunLayout(
            (SeriesSelection("shared/current", "Current", (("case", "shared/case"),)),),
            (RunRow("case", "Case"),),
            "median",
            "ns",
        )
        row = next(csv.DictReader(io.StringIO(serialize_run_csv(evidence, layout).decode())))
        table = render_run_table(evidence, layout)
        assert f"working-tree snapshot based on commit {row['revision']}" in table
        assert f"measured source SHA-256 {row['source_sha256']}" in table
        assert f"v1.1.0, revision {row['revision']}" not in table
        assert serialize_evidence(evidence) == original

    def test_full_report_rejects_nonfinite_derived_ratios(self) -> None:
        evidence = measure_pair(self.root, plan(self.log, ("shared",)), PAIR, progress=self.quiet)
        raw = json.loads(evidence.payload)
        for phase, point in (("baseline", 1e308), ("current", 1e-308)):
            case = raw["units"][0]["observations"][phase]["sample"]["cases"][0]
            estimates = {
                statistic: {"point_estimate": point, "confidence_interval": {"confidence_level": 0.95, "lower_bound": point, "upper_bound": point}}
                for statistic in ("mean", "median")
            }
            case["estimates"] = base64.b64encode(deterministic_json(estimates)).decode("ascii")
            case["sample"] = base64.b64encode(deterministic_json({"iters": [1, 1], "times": [point, point]})).decode("ascii")
        retained = replace(evidence, payload=deterministic_json(raw))
        assert len(parse_suite_run(retained).observations) == 2
        with pytest.raises(ValueError, match="finite"):
            render_run(retained)

    def test_versioned_schedule_vectors_and_counterbalance(self, subtests):
        # Fixed version-1 rank vectors, independently checked using OpenSSL's
        # SHA-256 command over the ASCII schedule records (no ambient RNG).
        for seed, expected in ((0, "CBCCBB"), (42, "BBCC"), (42, "BBCCCB"), (2**64 - 1, "CBBCCB")):
            with subtests.test(seed=seed, trials=len(expected)):
                schedule = TrialSchedule(len(expected), RandomizedOrder(seed))
                phases = tuple(("current", "baseline") if first == "C" else ("baseline", "current") for first in expected)
                assert schedule.phases == phases
                assert parse_schedule(schedule.document()).phases == phases
        for count in (2, 6, 1000):
            with subtests.test(count=count):
                assert TrialSchedule(count).phases == (("baseline", "current"), ("current", "baseline")) * (count // 2)
                for seed in (0, 42, 2**64 - 1):
                    phases = TrialSchedule(count, RandomizedOrder(seed)).phases
                    assert len(phases) == count
                    assert phases.count(("baseline", "current")) == count // 2
                    assert phases.count(("current", "baseline")) == count // 2

    def test_schedule_order_variants_validate_construction_and_replacement(self, subtests):
        randomized = TrialSchedule(6, RandomizedOrder(42))
        assert randomized.order == RandomizedOrder(42)
        assert parse_schedule(randomized.document()) == randomized
        sequential = replace(randomized, trials=1, order=SequentialOrder())
        assert sequential.document() == {"trials": 1, "order": "sequential", "seed": None, "phases": [["baseline", "current"]]}
        assert replace(randomized, order=AlternatingOrder()).phases == (("baseline", "current"), ("current", "baseline")) * 3
        for seed in (None, True, -1, 2**64, 1.0, "42"):
            with subtests.test(seed=seed), pytest.raises(ValueError, match="unsigned 64-bit seed"):
                RandomizedOrder(seed)  # ty: ignore[invalid-argument-type]  Exercise untyped runtime callers.
        with pytest.raises(TypeError, match="trial order requires"):
            TrialSchedule(2, "randomized")  # ty: ignore[invalid-argument-type]  Exercise untyped runtime callers.
        with pytest.raises(ValueError, match="even number"):
            replace(randomized, trials=3)
        for order, seed in (("alternating", 0), ("sequential", 42), ("randomized", None), ("randomized", True), ("unknown", None)):
            with subtests.test(order=order, seed=seed), pytest.raises(ValueError):
                parse_schedule({"trials": 2, "order": order, "seed": seed})

    def test_schedules_execute_declared_order_and_keep_original_trial_bytes(self, monkeypatch):
        for schedule in (TrialSchedule(), TrialSchedule(4, RandomizedOrder(42)), TrialSchedule(1, SequentialOrder())):
            self.log.unlink(missing_ok=True)
            selected, evidence = self.scheduled_fixture(schedule)
            observed = [line.split()[-1] for line in self.log.read_text().splitlines() if " measure " in line]
            assert observed == ["old" if phase == "baseline" else "new" for pair in schedule.phases for phase in pair]
            assert parse_schedule(schedule.document()) == schedule
            run = validate_run_evidence(evidence)
            assert isinstance(run, ScheduledRun)
            assert run.plan.document() == selected.document()
            # A caller selects a trial explicitly before using phase/series views.
            assert len(parse_suite_run(select_trial(evidence, 1)).phases) == 2
            if not isinstance(schedule.order, RandomizedOrder):
                document = schedule.document()
                del document["seed"]
                assert parse_schedule(document) == schedule
                document["phases"] = [["current", "current"]]
                with pytest.raises(ValueError, match="phases differ"):
                    parse_schedule(document)
            for index, trial in enumerate(run.trials):
                assert serialize_evidence(select_trial(evidence, index + 1)) == serialize_evidence(trial)
                for _, _, sample, _ in parse_suite_run(trial).observations:
                    assert sample.cases[0].sample.endswith(b"\r\n")
            with monkeypatch.context() as scoped:
                scoped.setattr("research_repo_tools.common_measurement.run_command_live", lambda *a, **kw: pytest.fail("read-only consumer"))
                # Observe the real parser and replay. Each trial should pay for each operation once.
                parsed = Recorder(suite_runs._parse_units)
                replayed = Recorder(scheduled_runs.replay_trial)
                ranks = Recorder(hashlib.sha256)
                scoped.setattr(suite_runs, "_parse_units", parsed)
                scoped.setattr(scheduled_runs, "replay_trial", replayed)
                scoped.setattr(trial_schedule, "hashlib", SimpleNamespace(sha256=ranks))
                report = render_run(evidence, title="Trial <script> & notes")
                assert len(parsed.calls) == schedule.trials
                assert [call.args[2] for call in replayed.calls] == list(range(1, schedule.trials + 1))
                assert len(ranks.calls) == (schedule.trials if isinstance(schedule.order, RandomizedOrder) else 0)
                assert b"Within-phase samples are not independent trials" in report
                assert b"Trial 1" in report
                assert b"Trial &lt;script&gt; &amp; notes" in report
        assert sum(order[0] == "current" for order in TrialSchedule(10, RandomizedOrder(9)).phases) == 5
        for args in ((3, AlternatingOrder()), (True, SequentialOrder())):
            with pytest.raises(ValueError):
                TrialSchedule(*args)

    def test_scheduled_report_embeds_trial_bodies_with_one_evidence_header(self, subtests):
        _, evidence = self.scheduled_fixture()
        before = serialize_evidence(evidence)
        for directory in ("data/", "data/" + "nested/" * 24):
            with subtests.test(directory=directory):
                report = render_run(
                    evidence,
                    title="Trial <script> & notes",
                    report_path="docs/report.md",
                    payload_path=directory + "run.json",
                    manifest_path=directory + "evidence.json",
                ).decode("utf-8")
                assert report.count("<!-- research-repo-tools/run-report/") == 1
                assert [line for line in report.splitlines() if line.startswith("# ")] == ["# Trial &lt;script&gt; &amp; notes"]
                assert report.count("Evidence:") == 1
                assert report.count("[run payload]") == 1
                assert report.count("[evidence envelope]") == 1
                for index in (1, 2):
                    assert f"## Trial {index}:" in report
                assert report.count("Semantic contract: shared-v1.") == 2
                assert report.count("Ratios are point estimates within one accepted paired suite.") == 2
                for name in ("run.json", "evidence.json"):
                    assert report.count("../" + directory + name) == 1
                if directory != "data/":
                    assert "[run payload][rrt-performance-link-1]" in report
                    assert "[evidence envelope][rrt-performance-link-2]" in report
        assert serialize_evidence(evidence) == before

    def test_scheduled_consumers_recheck_later_trial_attribution(self, subtests):
        selected, evidence = self.scheduled_fixture()
        run = validate_run_policy(evidence, selected, release=True)
        assert isinstance(run, ScheduledRun)
        assert run_identity(evidence).encode() in render_run(evidence)

        # The second trial is valid in isolation, including its new manifest
        # and identity, but its journal never recorded a reused suite.
        second = run.trials[1]
        document = json.loads(second.payload)
        assert document["reused"] == []
        document["reused"] = ["shared"]
        changed = replace(second, payload=deterministic_json(document))
        outer = json.loads(evidence.payload)
        payload, manifest = serialize_evidence(changed)
        outer["trials"][1].update(
            payload=base64.b64encode(payload).decode("ascii"), manifest=base64.b64encode(manifest).decode("ascii"), identity=run_identity(changed)
        )
        conflicting = replace(evidence, payload=deterministic_json(outer))
        for name, consume in (
            ("identity", lambda: run_identity(conflicting)),
            ("report", lambda: render_run(conflicting)),
            ("first trial", lambda: select_trial(conflicting, 1)),
            ("release", lambda: validate_run_policy(conflicting, selected, release=True)),
        ):
            with subtests.test(consumer=name), pytest.raises(ValueError, match="committed recovery lifecycle"):
                consume()

    def test_scheduled_absolute_evidence_cannot_be_promoted_without_shared_workloads(self):
        selected, evidence = self.scheduled_fixture(TrialSchedule(1, SequentialOrder()), selected=plan(self.log, ("new",), owner="local"))
        assert isinstance(validate_run_policy(evidence, selected), ScheduledRun)
        assert b"new/case" in render_run(evidence)
        with pytest.raises(ValueError, match="no eligible shared workloads"):
            validate_run_policy(evidence, selected, release=True)

    def test_recovery_requires_prepared_provenance_before_replay(self, subtests):
        _, evidence = self.scheduled_fixture(TrialSchedule(1, SequentialOrder()))
        original = serialize_evidence(evidence)
        for field in (
            "host",
            "command",
            "gate-command",
            "environment",
            "source-inventory",
            "harness-inventory",
            "original-source-inventory",
            "original-source-sha256",
        ):
            raw = json.loads(evidence.payload)
            context = raw["trials"][0]["lifecycle"]["events"][0]["prepared"]["shared"]["baseline"]["context"]
            del context[field]
            with subtests.test(field=field), pytest.raises(ValueError, match=f"missing {field}"):
                parse_scheduled_run(replace(evidence, payload=deterministic_json(raw)))
        raw = json.loads(evidence.payload)
        raw["trials"][0]["lifecycle"]["events"][0]["prepared"]["shared"]["baseline"]["context"]["gate-status"] = "passed"
        with pytest.raises(ValueError, match="prepared phase"):
            parse_scheduled_run(replace(evidence, payload=deterministic_json(raw)))
        assert serialize_evidence(evidence) == original
        assert len(parse_scheduled_run(evidence).trials) == 1

    def test_schedule_rejects_changed_receipts_trials_and_declarations(self, subtests):
        selected, evidence = self.scheduled_fixture()
        for diagnostic, change in (
            ("trial inventory differs", lambda raw: raw["trials"].pop()),
            ("trial identity/order differs", lambda raw: raw["trials"].reverse()),
            ("trial sessions must be unique", lambda raw: raw["trials"][1].update(session=raw["trials"][0]["session"])),
            ("trial intervals overlap", lambda raw: raw["trials"][1].update(started_ns=0)),
            ("changed trial payload identity", lambda raw: raw["trials"][0].update(identity="0" * 64)),
            ("schedule phases differ", lambda raw: raw["declaration"]["schedule"].update(order="sequential")),
            ("recovery event outside", lambda raw: raw["trials"][0]["lifecycle"]["events"].reverse()),
            ("recovery sessions must be unique", lambda raw: raw["trials"][0]["lifecycle"]["events"][1].update(session=raw["trials"][0]["session"])),
            ("recovery phase order differs", lambda raw: raw["trials"][0]["lifecycle"]["events"][0]["prepared"]["shared"].pop("current")),
        ):
            raw = json.loads(evidence.payload)
            change(raw)
            with subtests.test(diagnostic=diagnostic), pytest.raises(ValueError, match=diagnostic):
                parse_scheduled_run(replace(evidence, payload=deterministic_json(raw)))
        raw = json.loads(evidence.payload)
        events = raw["trials"][0]["lifecycle"]["events"]
        first_phase = next(index for index, event in enumerate(events) if event["kind"] == "phase-complete")
        prefix = [dict(event) for event in events[: first_phase + 1]]
        for index, event in enumerate(prefix[:-1], start=1):
            event["at_ns"] = index
        assert prefix[-2]["kind"] == "phase-start"
        prefix[-1].update(started_ns=prefix[-2]["at_ns"], finished_ns=first_phase + 1)
        replay_trial(prefix, selected, 1)
        prefix[-1]["started_ns"] = float(prefix[-2]["at_ns"])
        with pytest.raises(ValueError, match="phase start must be an integer"):
            replay_trial(prefix, selected, 1)
        last_phase = max(index for index, event in enumerate(events) if event["kind"] == "phase-complete")
        complete = events[last_phase]
        events.insert(
            last_phase,
            {
                "trial": 1,
                "kind": "phase-failed",
                "phase": complete["phase"],
                "started_ns": complete["started_ns"],
                "at_ns": complete["finished_ns"],
                "reason": "CalledProcessError",
                "output": {"status": "absent", "files": {}, "reason": "no output observed"},
            },
        )
        with pytest.raises(ValueError, match="completion lacks its original start"):
            parse_scheduled_run(replace(evidence, payload=deterministic_json(raw)))
        # Older complete v5 records remain exact and receive no lifecycle.
        legacy = json.loads(evidence.payload)
        for trial in legacy["trials"]:
            trial.pop("lifecycle")
        legacy_evidence = replace(evidence, payload=deterministic_json(legacy))
        legacy_bytes = serialize_evidence(legacy_evidence)
        assert serialize_evidence(parse_evidence(*legacy_bytes)) == legacy_bytes
        assert len(parse_scheduled_run(legacy_evidence).trials) == len(legacy["trials"])
        assert b"Collection:" not in render_run(legacy_evidence)
        for document, history in ((evidence, True), (legacy_evidence, False)):
            for damage, change, diagnostic in (
                ("order", lambda trials: trials[1]["receipts"].reverse(), "phase execution order/interval"),
                ("missing", lambda trials: trials[0]["receipts"].pop(), "phase receipt inventory differs"),
                ("time", lambda trials: trials[0]["receipts"][0].update(finished_ns=0), "phase execution order/interval"),
            ):
                with subtests.test(lifecycle=history, damage=damage):
                    damaged = json.loads(document.payload)
                    change(damaged["trials"])
                    with pytest.raises(ValueError, match="trial differs from committed recovery lifecycle" if history else diagnostic):
                        parse_scheduled_run(replace(document, payload=deterministic_json(damaged)))
        with pytest.raises(ValueError, match="declaration changed"):
            validate_run_policy(evidence, replace(selected, schedule=TrialSchedule(2, RandomizedOrder(1))))
        with pytest.raises(ValueError, match="explicit trial"):
            render_run_table(
                evidence, RunLayout((SeriesSelection("shared/current", "Current", (("row", "shared/case"),)),), (RunRow("row", "Row"),), "median", "ns")
            )

    def test_repeated_trial_session_is_rejected_before_checkpoint_commit(self, monkeypatch):
        checkpoint = self.root / "repeated-session"
        monkeypatch.setattr(scheduled_runs, "uuid", SimpleNamespace(uuid4=lambda: UUID(hex="f" * 32)))
        with pytest.raises(ValueError, match="trial sessions must be unique"):
            self.scheduled_fixture(TrialSchedule(4), checkpoint=checkpoint)
        assert (checkpoint / "unit-trial-1.json").is_file()
        assert (checkpoint / "unit-started-trial-2.json").is_file()
        assert not (checkpoint / "unit-trial-2.json").exists()
        assert not (checkpoint / "unit-started-trial-3.json").exists()

    def test_schedule_resume_retains_exact_bytes_and_reconstructs_committed_trial(self):
        checkpoint = self.root / "scheduled"
        selected, evidence = self.scheduled_fixture(checkpoint=checkpoint)
        original = {path.name: path.read_bytes() for path in checkpoint.glob("*.json")}
        marker = checkpoint / "unit-started-trial-1.json"
        record = json.loads(original[marker.name])
        assert record["unit"]["trial"] == 1
        record["unit"]["trial"] = True
        record["sha256"] = hashlib.sha256(deterministic_json(record["unit"])).hexdigest()
        marker.write_bytes(deterministic_json(record))
        with pytest.raises(ValueError, match="started/completed prefix"):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        marker.write_bytes(original[marker.name])

        def no_measure(command, args=(), **kwargs):
            if "measure" in args:
                raise AssertionError("completed resume must not measure")
            return run_command_live(command, args, **kwargs)

        with substitute("research_repo_tools.common_measurement.run_command_live", no_measure):
            resumed = measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
            assert serialize_evidence(resumed) == serialize_evidence(evidence)
            with pytest.raises(ValueError, match="identity changed"):
                measure_pair(self.root, replace(selected, schedule=TrialSchedule(4)), PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        assert original == {path.name: path.read_bytes() for path in checkpoint.glob("*.json")}
        before_calls = self.log.read_bytes()
        with (
            substitute("research_repo_tools.measurement.capture_host", returns(replace(HOST, cpu="other CPU"))),
            pytest.raises(ValueError, match="checkpoint observations"),
        ):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        assert [line for line in self.log.read_bytes().splitlines() if b" measure " in line] == [
            line for line in before_calls.splitlines() if b" measure " in line
        ]
        (checkpoint / "unit-trial-2.json").unlink()
        # The new journal independently retained every paired unit, phase raw
        # file, and completed lifecycle before the outer trial commit. Rebuild
        # that missing receipt exactly, with no replacement measurement.
        with substitute("research_repo_tools.common_measurement.run_command_live", no_measure):
            recovered = measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        assert serialize_evidence(recovered) == serialize_evidence(evidence)
        assert original == {path.name: path.read_bytes() for path in checkpoint.glob("*.json")}
        # A failure after real output exists preserves the started marker and
        # never invents a completed receipt or repeats the hidden observations.
        failed = self.root / "failed-schedule"

        def fail(command, args=(), **kwargs):
            result = run_command_live(command, args, **kwargs)
            if "measure" in args:
                raise RuntimeError("after timing output")
            return result

        with substitute("research_repo_tools.common_measurement.run_command_live", fail), pytest.raises(RuntimeError):
            measure_pair(self.root, selected, PAIR, checkpoint=failed, progress=self.quiet)
        assert (failed / "unit-started-trial-1.json").exists()
        assert not (failed / "unit-trial-1.json").exists()

    def test_scheduled_resume_preserves_pairs_and_abandoned_phase_bytes(self, subtests):
        for schedule in (TrialSchedule(1, SequentialOrder()), TrialSchedule(2), TrialSchedule(4, RandomizedOrder(42))):
            checkpoint = self.root / f"recover-{schedule.document()['order']}"
            selected = replace(plan(self.log, ("shared", "later")), schedule=schedule)
            self.log.unlink(missing_ok=True)
            second_phase = schedule.phases[0][1]
            revision = b"new" if second_phase == "current" else b"old"

            with subtests.test(schedule=schedule):
                for attempt in range(2):
                    with interrupt_later_measurement(revision), pytest.raises(KeyboardInterrupt):
                        measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=attempt > 0, progress=self.quiet)
                header = json.loads((checkpoint / "header.json").read_bytes())
                with open_checkpoint(checkpoint, header["identity"], tuple(header["units"]), resume=True, events=True) as journal:
                    events = journal.read_events()
                first = next(event["unit"] for event in events if event["kind"] == "suite-complete")
                assert isinstance(first, dict)
                assert first["name"] == "shared"
                abandoned = [event for event in events if event["kind"] == "phase-complete" and event["phase"] == schedule.phases[0][0]]
                assert len(abandoned) == 3  # shared, then two incomplete later pairs
                retained_bytes = (checkpoint / "events.jsonl").read_bytes()
                evidence = measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
                assert (checkpoint / "events.jsonl").read_bytes().startswith(retained_bytes)
                validate_run_policy(evidence, selected, release=True)
                trial = parse_suite_run(select_trial(evidence, 1))
                assert deterministic_json(trial.units[0]) == deterministic_json(first)
                calls = [line for line in self.log.read_text().splitlines() if " measure " in line]
                first_revision = "old" if schedule.phases[0][0] == "baseline" else "new"
                assert calls.count("shared measure old") == schedule.trials
                assert calls.count("shared measure new") == schedule.trials
                assert calls.count(f"later measure {first_revision}") == schedule.trials + 2
                assert calls.count(f"later measure {revision.decode()}") == schedule.trials
                lifecycle = json.loads(evidence.payload)["trials"][0]["lifecycle"]
                if schedule.trials == 1:
                    original = serialize_evidence(evidence)
                    for gate in (None, "failed"):
                        raw = json.loads(evidence.payload)
                        events = raw["trials"][0]["lifecycle"]["events"]
                        interrupted = next(i for i, event in enumerate(events) if event["kind"] == "abandoned")
                        completed = next(event for event in reversed(events[:interrupted]) if event["kind"] == "phase-complete")
                        context = completed["source"]["context"]
                        assert context.pop("gate-status") == "passed"
                        if gate is not None:
                            context["gate-status"] = gate
                        with subtests.test(gate=gate), pytest.raises(ValueError, match="passed gate"):
                            parse_scheduled_run(replace(evidence, payload=deterministic_json(raw)))
                    assert serialize_evidence(evidence) == original
                assert sum(event["kind"] == "abandoned" for event in lifecycle["events"]) == 2
                assert sum(event["kind"] == "segment" for event in lifecycle["events"]) == 3
                with substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("offline consumer"))):
                    assert b"2 abandoned" in render_run(evidence)

    def test_scheduled_partial_failure_drift_and_corrupt_events_reject_before_measurement(self):
        selected = replace(plan(self.log, ("shared", "later")), schedule=TrialSchedule(1, SequentialOrder()))
        checkpoint = self.root / "partial-recovery"

        def fail(command, args=(), **kwargs):
            result = run_command_live(command, args, **kwargs)
            if args[1:3] == ("later", "measure"):
                (kwargs["cwd"] / "target/criterion/empty.bin").write_bytes(b"")
                (kwargs["cwd"] / "target/criterion/binary.bin").write_bytes(b"\x00\xff\r\n")
                raise RuntimeError("process failed after writing partial output")
            return result

        with substitute("research_repo_tools.common_measurement.run_command_live", fail), pytest.raises(RuntimeError):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, progress=self.quiet)
        original = (checkpoint / "events.jsonl").read_bytes()
        failed_output = [event for line in original.splitlines() if (event := json.loads(line)["event"])["kind"] == "phase-failed"]
        assert len(failed_output) == 1
        assert failed_output[0]["output"]["status"] == "retained"
        assert base64.b64decode(failed_output[0]["output"]["files"]["empty.bin"]) == b""
        assert base64.b64decode(failed_output[0]["output"]["files"]["binary.bin"]) == b"\x00\xff\r\n"
        assert base64.b64decode(failed_output[0]["output"]["files"]["later/new/sample.json"]) == b'{"iters": [1, 1], "times": [5, 5]}\r\n'
        before = self.log.read_bytes()
        with (
            substitute("research_repo_tools.measurement.capture_host", returns(replace(HOST, cpu="different"))),
            pytest.raises(ValueError, match="checkpoint observations"),
        ):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        assert (checkpoint / "events.jsonl").read_bytes() == original
        assert [line for line in before.splitlines() if b" measure " in line] == [line for line in self.log.read_bytes().splitlines() if b" measure " in line]
        with temporary_mapping(os.environ, {"RECOVERY_INPUT_CHANGE": "different"}), pytest.raises(ValueError, match="identity changed"):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        drift = {tag: dict(files) for tag, files in self.revisions.items()}
        drift[PAIR.current]["revision"] = b"changed source"
        with substitute("research_repo_tools.source_exports._git", git_model(drift)), pytest.raises(ValueError, match="identity changed"):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        (checkpoint / ".writer").mkdir()
        with pytest.raises(ValueError, match="writer"):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        (checkpoint / ".writer").rmdir()
        for data in (original[:-1], original + b'{"event":', original.replace(b'"sequence":1,', b'"sequence":0,', 1)):
            (checkpoint / "events.jsonl").write_bytes(data)
            with (
                substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("corruption must reject before commands"))),
                pytest.raises(ValueError),
            ):
                measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
            assert (checkpoint / "events.jsonl").read_bytes() == data
        (checkpoint / "events.jsonl").write_bytes(original)
        evidence = measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        validate_run_policy(evidence, selected, release=True)

    def test_integer_timing_budget_survives_scheduled_evidence_replay(self):
        base = plan(self.log, ("shared",))
        suite = replace(base.suites[0], nominal_seconds_per_case=5)
        selected = replace(base, suites=(suite,), schedule=TrialSchedule(1, SequentialOrder()))
        evidence = measure_pair(self.root, selected, PAIR, progress=self.quiet)
        validate_run_policy(evidence, selected, release=True)

    def test_backward_clock_between_trials_preserves_resumable_prefix(self):
        selected = replace(plan(self.log, ("shared",)), schedule=TrialSchedule(2, AlternatingOrder()))
        checkpoint = self.root / "between-trials"
        now = [time.time_ns()]
        append = Checkpoint.append_event
        persisted = []

        def step_after_first_trial(journal, event):
            append(journal, event)
            persisted.append(event)
            if event["kind"] == "segment-end":
                now[0] = 1

        with (
            attribute(Checkpoint, "append_event", step_after_first_trial),
            substitute("research_repo_tools.scheduled_runs.time.time_ns", lambda: now[0]),
            pytest.raises(ValueError, match="recovery event intervals overlap or are reordered"),
        ):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, progress=self.quiet)
        assert {event["trial"] for event in persisted} == {1}
        assert self.log.read_text().count(" measure ") == 2
        evidence = measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        validate_run_policy(evidence, selected, release=True)
        assert self.log.read_text().count(" measure ") == 4

    def test_scheduled_backward_clock_never_persists_reordered_events(self):
        selected = replace(plan(self.log, ("shared",)), schedule=TrialSchedule(1, SequentialOrder()))
        checkpoint = self.root / "clock-recovery"
        now = [time.time_ns()]
        append = Checkpoint.append_event
        persisted = []

        def append_then_step_back(journal, event):
            append(journal, event)
            persisted.append(event)
            if event["kind"] == "suite-start":
                now[0] = 0

        with (
            attribute(Checkpoint, "append_event", append_then_step_back),
            substitute("research_repo_tools.scheduled_runs.time.time_ns", lambda: now[0]),
            pytest.raises(BaseExceptionGroup) as caught,
        ):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, progress=self.quiet)
        assert "recovery event intervals overlap or are reordered" in format_exception_diagnostics(caught.value)
        assert [event["kind"] for event in persisted] == ["segment", "suite-start"]
        assert " measure " not in self.log.read_text()
        original = {path.name: path.read_bytes() for path in checkpoint.iterdir()}
        header = json.loads(original["header.json"])
        with open_checkpoint(checkpoint, header["identity"], tuple(header["units"]), resume=True, events=True) as journal:
            assert journal.read_events() == persisted
        assert replay_trial(persisted, selected, 1).opened

        # Recovery also rejects a backward abandonment/segment timestamp before
        # changing the valid prefix or invoking a new measurement.
        with (
            substitute("research_repo_tools.scheduled_runs.time.time_ns", returns(0)),
            pytest.raises(BaseExceptionGroup) as caught,
        ):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        assert "recovery event intervals overlap or are reordered" in format_exception_diagnostics(caught.value)
        assert {path.name: path.read_bytes() for path in checkpoint.iterdir()} == original
        assert " measure " not in self.log.read_text()
        evidence = measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
        validate_run_policy(evidence, selected, release=True)
        calls = self.log.read_text().splitlines()
        assert calls.count("shared measure old") == 1
        assert calls.count("shared measure new") == 1

    def test_scheduled_durable_event_failure_replays_disk_before_recovery(self, subtests):
        for kind, timestamp in (("phase-complete", None), ("suite-complete", None), ("segment-end", None), ("segment-end", 0)):
            checkpoint = self.root / f"durable-{kind}-{timestamp}"
            selected = replace(plan(self.log, ("shared",)), schedule=TrialSchedule(1, SequentialOrder()))
            append = Checkpoint.append_event
            failed = False

            def append_then_fail(journal, event):
                nonlocal failed
                append(journal, event)
                if event["kind"] == kind and not failed:
                    failed = True
                    raise OSError("durable append returned an error")

            self.log.unlink(missing_ok=True)
            with subtests.test(kind=kind, timestamp=timestamp), ExitStack() as clock:
                if timestamp is not None:
                    clock.enter_context(substitute("research_repo_tools.scheduled_runs.time.time_ns", returns(timestamp)))
                with attribute(Checkpoint, "append_event", append_then_fail), pytest.raises(OSError):
                    measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, progress=self.quiet)
                prefix = (checkpoint / "events.jsonl").read_bytes()
                evidence = measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)
                validate_run_policy(evidence, selected, release=True)
                assert (checkpoint / "events.jsonl").read_bytes().startswith(prefix)
                calls = self.log.read_text().splitlines()
                assert calls.count("shared measure old") == (2 if kind == "phase-complete" else 1)
                assert calls.count("shared measure new") == 1
                events = json.loads(evidence.payload)["trials"][0]["lifecycle"]["events"]
                if kind == "suite-complete":
                    assert events[-1]["kind"] == "recovered-end"
                    assert "finished_ns" not in next(event for event in events if event["kind"] == "abandoned")

    def test_legacy_interrupted_schedule_still_rejects_unretained_timings(self):
        checkpoint = self.root / "legacy-schedule"
        selected, _ = self.scheduled_fixture(checkpoint=checkpoint)
        header = json.loads((checkpoint / "header.json").read_bytes())
        header["schema"] = "research-repo-tools/acquisition-checkpoint/v1"
        (checkpoint / "header.json").write_bytes(deterministic_json(header))
        (checkpoint / "events.jsonl").unlink()
        for index in (1, 2):
            (checkpoint / f"unit-trial-{index}.json").unlink()
        (checkpoint / "unit-started-trial-2.json").unlink()
        unit = {"trial": 1}
        (checkpoint / "unit-started-trial-1.json").write_bytes(
            deterministic_json({"unit": unit, "sha256": hashlib.sha256(deterministic_json(unit)).hexdigest()})
        )
        with (
            substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("legacy rejection before commands"))),
            pytest.raises(ValueError, match="interrupted trial"),
        ):
            measure_pair(self.root, selected, PAIR, checkpoint=checkpoint, resume=True, progress=self.quiet)


@dataclass(frozen=True)
class AcceptedCandidate:
    evidence: Evidence
    policy: CandidatePolicy
    accepted: bytes
    provider: Recorder
    verify: partial[bytes]


class TestCandidatePublication(AcquisitionCase):
    def write_candidate_command(self, policy):
        """Write the minimal native policy and return the shared candidate CLI arguments."""
        (self.root / "native.toml").write_bytes(
            b'schema=1\nrepository="example/library"\npackage="fixture"\nworkflow=".github/workflows/ci.yml"\nworkflow-name="CI"\nartifact-prefix="evidence"\nguarantee="signed-source"\njobs=[{name="native",steps=["Checks"]}]\n[signing-job]\nname="sign"\nsteps=["Sign"]\n'
        )
        command = ["--root", str(self.root), "release", "evidence", "candidate", "native.toml", "--checkout", "."]
        inputs = ["--payload", "run.json", "--manifest", "evidence.json", "--policy", "policy.json"]
        return [*command, *inputs, "--acquisition-sha256", acquisition_assertion_digest(policy)]

    def prepare_report_tree(self):
        # A previous independently retained run establishes a nonempty
        # history before this release's single acquisition begins.
        _, historical = self.scheduled_fixture()
        for name, data in zip(("prior-run.json", "prior-evidence.json"), serialize_evidence(historical), strict=True):
            (self.root / name).write_bytes(data)
        (self.root / "report.toml").write_bytes(b'schema=2\ncurrent="docs/performance.md"\narchive="docs/performance-runs"\ntitle="Complete measurements"\n')
        publish_publication(load_run_report_plan(self.root, "report.toml", payload="prior-run.json", manifest="prior-evidence.json"))
        history = {f"docs/{name}": data for name, data in snapshot(self.root / "docs").items()}
        self.prior_history = {name: data for name, data in history.items() if "/runs/" in name}
        self.prepare_sources({"report.toml": (self.root / "report.toml").read_bytes(), **history})
        reports = (name for name in self.prior_history if name.endswith("report.md"))
        return ("README.md", "docs/performance-runs/runs/unindexed/report.md", *reports)

    def prepare_sources(self, history=None):
        sources = {**self.revisions["v1.1.0"], "README.md": b"before\r\n", "revision": b"candidate"}
        for name, data in sources.items():
            (self.root / name).write_bytes(data)
        self.acquisition_tree = sources | (history or {})
        self.inventory = set(self.acquisition_tree)
        self.stack.enter_context(substitute("research_repo_tools.source_exports.select_files", lambda root, **kwargs: tuple(sorted(self.inventory))))

    @pytest.fixture
    def candidate(self):
        self.prepare_sources()
        selected, evidence = self.scheduled_fixture(outputs=("README.md",), working_tree=True)
        return self.verify_candidate(evidence, self.freeze_policy(selected, evidence))

    @pytest.fixture
    def published(self):
        return self.publish_candidate()

    def publish_candidate(self, *, owner="local", current_sources=(), capture=None):
        outputs = self.prepare_report_tree()
        overrides = {"current": (*SUITE_SOURCES, *current_sources)} if current_sources else {}
        selection = plan(self.log, ("shared",), owner=owner, phase_sources=overrides)
        selected, evidence = self.scheduled_fixture(outputs=("README.md",) if current_sources else outputs, working_tree=True, selected=selection)
        return self.publish_report(selected, evidence, owner=owner, capture=capture)

    @pytest.fixture
    def recovered(self, benchmark_revisions):
        benchmark_revisions[PAIR.baseline]["README.md"] = b"immutable historical compiler input\r\n"
        shared = (*SUITE_SOURCES, "bench.rs")
        historical = plan(self.log, ("shared", "later"), owner="local", sources=shared, phase_sources={"baseline": (*shared, "README.md")})
        selected = replace(historical, schedule=TrialSchedule(1, SequentialOrder()), outputs=self.prepare_report_tree())
        measure = partial(measure_pair, self.root, selected, PAIR, working_tree=True, checkpoint=self.root / "candidate-checkpoint", progress=self.quiet)
        with interrupt_later_measurement(b"candidate"), pytest.raises(KeyboardInterrupt):
            measure()
        return self.publish_report(selected, measure(resume=True))

    def capture(self, policy, *, subtests):
        from research_repo_tools.performance_release import Preparation

        (self.root / "release.toml").write_bytes(
            b'schema=1\nrepository="example/library"\nmeasurement="measure.toml"\nreport="report.toml"\n'
            b'publication="publish.toml"\npreparation="prepare.json"\npayload="run.json"\nmanifest="evidence.json"\n'
        )
        owner = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve() / "original"
        preparation = Preparation("example/library", "measure.toml", "0" * 64, "1.1.0", PAIR, "b" * 40, "a" * 40, True)
        cli = ["--root", str(self.root), "performance", "capture", "release.toml", "--owner", str(owner)]
        environment = {}
        if policy.acquisition_owner == "github-actions":
            cli.append("--hosted")
            environment = {
                "GITHUB_ACTIONS": "true",
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "GITHUB_REF_NAME": "main",
                "GITHUB_REF_TYPE": "branch",
                "GITHUB_REPOSITORY": "example/library",
                "GITHUB_RUN_ATTEMPT": "2",
                "GITHUB_RUN_ID": "41",
                "GITHUB_SHA": "b" * 40,
                "GITHUB_WORKFLOW_REF": "example/library/.github/workflows/bench.yml@refs/heads/main",
            }
        with (
            substitute("research_repo_tools.candidate_handoff.load_preparation", returns(preparation)),
            substitute("research_repo_tools.candidate_handoff.load_measurement", returns(policy.measurement)),
            temporary_mapping(os.environ, environment),
        ):
            (self.root / "correctness.toml").write_bytes(
                b'schema=1\n[release-tests]\nordinary=["unit"]\nslow=["stress"]\ninputs=["docs/performance.md"]\nprobes=[["tool","--version"]]\n'
                b'[[checks]]\nname="unit"\ncommand=["tool"]\n[[checks]]\nname="stress"\ncommand=["tool"]\n'
            )
            (self.root / "conflicting.toml").write_bytes((self.root / "release.toml").read_bytes() + b'correctness="correctness.toml"\n')
            conflict = ["conflicting.toml" if arg == "release.toml" else arg for arg in cli]
            protected = self.root / "docs/performance.md"
            previous_report = protected.read_bytes()
            for captured in (False, True):
                with subtests.test(existing_handoff=captured):
                    errors = io.StringIO()
                    with redirect_stderr(errors):
                        assert main([*conflict, "--promote"]) == 1
                    assert "duplicate target" in errors.getvalue()
                    assert protected.read_bytes() == previous_report
                    assert (owner / "publication.json").exists() == captured
                    if not captured:
                        assert main(cli) == 0
            assert (owner / "policy.json").read_bytes() == self.pending_bytes
            assert (owner / "publication.json").read_bytes() == self.publication_receipt
            assert (owner / "run.json").read_bytes() == self.original_evidence_bytes[0]
            assert (owner / "evidence.json").read_bytes() == self.original_evidence_bytes[1]
            if environment:
                self.hosted_producer = (owner / "producer.json").read_bytes()
            assert not (self.root / f"docs/performance-runs/runs/{policy.identity}").exists()
            digest = owner / "publication.sha256"
            original_digest = digest.read_bytes()
            digest.write_bytes(b"conflicting digest")
            assert main([*cli, "--promote"]) != 0
            assert digest.read_bytes() == b"conflicting digest"
            digest.write_bytes(original_digest)
            assert main([*cli, "--promote"]) == 0

    def publish_report(self, selected, evidence, *, owner="local", capture=None):
        payload, envelope = serialize_evidence(evidence)
        self.original_evidence_bytes = (payload, b" \r\n" + envelope.replace(b"\n", b"\r\n"))
        evidence = parse_evidence(*self.original_evidence_bytes)
        policy = self.freeze_policy(selected, evidence, owner=owner, report="report.toml")
        write_run(self.root, evidence)
        publication, receipt = plan_candidate_publication(self.root, "run.json", "evidence.json", policy, acquisition_sha256=self.proof["acquisition_sha256"])
        self.publication_receipt = receipt
        self.publication_digest = hashlib.sha256(receipt).hexdigest()
        self.prior_publication = dict(publication.originals)
        self.proof.update(publication_receipt=receipt, publication_sha256=self.publication_digest)
        if capture is None:
            publish_publication(publication)
        else:
            capture(policy)
        self.inventory.update(name for name, _ in publication.outputs)
        return self.verify_candidate(evidence, policy)

    def freeze_policy(self, selected, evidence, *, owner="local", report=None):
        """Pin the acquisition before final-tree edits and prohibit a second measurement for the rest of the test."""
        policy = CandidatePolicy(
            "example/library",
            PAIR.current,
            None,
            owner,
            run_identity(evidence),
            selected,
            dict(evidence.sources)["current"],
            tuple(
                (index + 1, suite, phase, source)
                for index, trial in enumerate(parse_scheduled_run(evidence).trials)
                for suite, phase, _, source in parse_suite_run(trial).observations
            ),
            report=report,
        )
        # Compare canonical bytes because JSON sorts context keys while plans retain tuple order.
        self.pending_bytes = serialize_candidate_policy(policy)
        pending = parse_candidate_policy(self.pending_bytes)
        assert pending.commit is None
        assert serialize_candidate_policy(pending) == self.pending_bytes
        self.proof: dict[str, Any] = {"acquisition_sha256": acquisition_assertion_digest(policy)}
        self.acquisition_log = self.log.read_bytes()
        self.stack.enter_context(substitute("research_repo_tools.common_measurement.run_command_live", raises(AssertionError("candidate must not reacquire"))))
        return policy

    def verify_candidate(self, evidence, policy):
        (self.root / "README.md").write_bytes(render_run(evidence))
        self.revisions["final"] = {name: (self.root / name).read_bytes() for name in self.inventory}
        policy = replace(policy, commit="c" * 40)
        assert acquisition_assertion_digest(policy) == self.proof["acquisition_sha256"]
        self.stack.enter_context(substitute("research_repo_tools.source_exports._git", git_model(self.revisions)))
        self.checkout_guard = self.stack.enter_context(substitute("research_repo_tools.candidate_reuse.require_release_checkout", Recorder()))
        native = {
            "artifact": {"id": 123, "digest": "sha256:" + "a" * 64},
            "commit": "c" * 40,
            "package": {"name": "fixture", "version": "1.1.0"},
            "run": {"id": 123, "run_attempt": 2, "head_sha": "c" * 40, "name": "CI", "path": ".github/workflows/ci.yml"},
            "policy": {
                "repository": "example/library",
                "event": "push",
                "ref": "refs/heads/main",
                "guarantee": "signed-source",
                "signing_job": {"sign": ["Sign"]},
            },
        }
        provider = Recorder(returns(deterministic_json(native)))
        self.stack.enter_context(substitute("research_repo_tools.candidate_reuse.verify_release_evidence", provider))
        verify = partial(
            verify_candidate_release, root=self.root, evidence=evidence, policy=policy, native_policy=NATIVE_POLICY, read=lambda endpoint: {}, **self.proof
        )
        accepted = verify()
        assert self.log.read_bytes() == self.acquisition_log
        return AcceptedCandidate(evidence, policy, accepted, provider, verify)

    def test_receive_hosted_candidate_requires_original_provider_and_attempt(self, subtests) -> None:
        from research_repo_tools.candidate_hosted import AcquisitionProducer, serialize_acquisition_producer

        captured = self.publish_candidate(owner="github-actions", capture=partial(self.capture, subtests=subtests))
        policy = replace(captured.policy, commit=None)
        payload, envelope = serialize_evidence(captured.evidence)
        producer = AcquisitionProducer(policy.repository, ".github/workflows/bench.yml", "workflow_dispatch", "main", policy.candidate.revision, 41, 2)
        files = {
            "acquisition.sha256": (acquisition_assertion_digest(policy) + "\n").encode(),
            "evidence.json": envelope,
            "policy.json": serialize_candidate_policy(policy),
            "producer.json": self.hosted_producer,
            "publication.json": self.publication_receipt,
            "publication.sha256": (self.publication_digest + "\n").encode(),
            "run.json": payload,
        }
        assert files["producer.json"] == serialize_acquisition_producer(producer)
        repository = {"id": 19, "full_name": policy.repository}
        run = {
            "id": 41,
            "run_attempt": 2,
            "workflow_id": 17,
            "path": producer.workflow,
            "event": producer.event,
            "head_branch": producer.branch,
            "head_sha": producer.commit,
            "status": "completed",
            "conclusion": "success",
            "repository": repository,
            "head_repository": repository,
        }
        artifact = {
            "id": 123,
            "name": "benchmark-acquisition-41-2",
            "digest": "sha256:" + "a" * 64,
            "size_in_bytes": 500,
            "expired": False,
            "workflow_run": {
                "id": 41,
                "head_sha": producer.commit,
                "head_branch": producer.branch,
                "repository_id": 19,
                "head_repository_id": 19,
            },
        }
        responses = {
            "actions/workflows/bench.yml": {"id": 17, "path": producer.workflow},
            "actions/runs/41/attempts/2": run,
            "actions/artifacts/123": artifact,
        }

        def read(endpoint, *, repository):
            assert repository == producer.repository
            return responses[endpoint]

        def download(repo, selected, destination, names, **kwargs):
            assert (repo, selected["id"], set(names)) == (producer.repository, 123, set(files))
            destination.mkdir()
            for name in names:
                (destination / name).write_bytes(files[name])

        owner = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve() / "hosted"
        command = ["--root", str(self.root), "release", "evidence", "receive-acquisition"]
        artifact_args = ["--artifact-id", "123", "--artifact-prefix", "benchmark-acquisition", "--artifact-sha256", "a" * 64]
        source = ["--attempt", "2", "--branch", producer.branch, "--commit", producer.commit, "--event", producer.event]
        workflow = ["--repository", producer.repository, "--run-id", "41", "--workflow", producer.workflow]
        args = [*command, *artifact_args, *source, "--output", str(owner), *workflow]
        with (
            substitute("research_repo_tools.release_interfaces.api", Recorder(read)) as provider,
            substitute("research_repo_tools.candidate_hosted.download_artifact", Recorder(download)) as download_zip,
        ):
            run["run_attempt"] = 3
            assert main(args) != 0
            run["run_attempt"] = 2
            artifact["expired"] = True
            assert main(args) != 0
            artifact["expired"] = False
            assert not download_zip.calls
            files["producer.json"] = serialize_acquisition_producer(replace(producer, attempt=1))
            assert main(args) != 0
            assert not owner.exists()
            files["producer.json"] = serialize_acquisition_producer(producer)
            assert main(args) == 0
            assert {name: (owner / name).read_bytes() for name in files} == files
            assert main(args) == 0
            provider.calls.clear()
            assert main([*args, "--artifact-id", "124"]) != 0
            assert not provider.calls

    def test_historical_compiler_input_and_recovered_candidate_publish_without_acquisition(self, recovered, subtests):
        evidence, policy = recovered.evidence, recovered.policy
        accepted = recovered.accepted
        parse_suite_plan_for_test = parse_suite_plan(json.loads(deterministic_json(policy.measurement.document())))
        assert deterministic_json(parse_suite_plan_for_test.document()) == deterministic_json(policy.measurement.document())
        assert parse_suite_plan_for_test.suites[0].measurement.phase_sources("baseline")[-1] == "README.md"
        for trial in parse_scheduled_run(evidence).trials:
            for _, phase, _, source in parse_suite_run(trial).observations:
                inventory = json.loads(dict(source.context)["original-source-inventory"])
                assert ("README.md" in inventory) == (phase == "baseline")
                original = json.loads(dict(source.context)["source-export"])
                readme = next(item for item in original["files"] if item[0] == "README.md")
                if phase == "baseline":
                    assert readme[1] == hashlib.sha256(b"immutable historical compiler input\r\n").hexdigest()
        write_run(self.root, evidence)
        (self.root / "policy.json").write_bytes(serialize_candidate_policy(policy))
        (self.root / "accepted.json").write_bytes(accepted)
        assert recovered.verify(expected=accepted) == accepted
        publish_publication(plan_candidate_archive(self.root, "run.json", "evidence.json", "policy.json", "accepted.json", "recovered.tar.gz"))
        assert serialize_evidence(verify_candidate_archive(self.root / "recovered.tar.gz", policy, accepted)) == serialize_evidence(evidence)
        assert self.log.read_bytes() == self.acquisition_log
        suite = policy.measurement.suites[0]
        for role in ("current", "harness", "workloads"):
            for name in ("README.md", "readme.md"):
                measurement = suite.measurement
                if role == "current":
                    measurement = replace(measurement, current=replace(measurement.current, sources=(*measurement.phase_sources("current"), name)))
                else:
                    measurement = replace(measurement, measurement=replace(measurement.measurement, **{role: (*getattr(measurement.measurement, role), name)}))
                with subtests.test(role=role, name=name), pytest.raises(ValueError, match="overlaps"):
                    replace(policy.measurement, suites=(replace(suite, measurement=measurement),))

    def test_generated_outputs_protect_explicit_current_source_patterns(self):
        with pytest.raises(ValueError, match="generated output overlaps acquisition inputs"):
            self.publish_candidate(current_sources=("docs/performance-runs/runs/*/report.md",))

    def test_phase_source_case_receipts_validate_windows_inventory(self):
        for files in self.revisions.values():
            files["MODULE.RS"] = b"// case-sensitive inventory\n"
        pattern = "*.rs" if os.name == "nt" else "*.RS"
        selection = plan(self.log, ("shared",), owner="local", phase_sources={"baseline": (pattern,), "current": (pattern,)})
        measured = selection.suites[0].measurement
        selected, evidence = self.scheduled_fixture(TrialSchedule(1, SequentialOrder()), selected=selection)
        for _, phase, _, source in parse_suite_run(select_trial(evidence, 1)).observations:
            context = dict(source.context)
            assert json.loads(context["source-inventory"]) == ["MODULE.RS"]
            assert context["phase-source-case-sensitive"] == ("false" if os.name == "nt" else "true")
            assert PureWindowsPath("MODULE.RS").full_match("*.rs")
            modeled = replace(measured, baseline=replace(measured.baseline, sources=("*.rs",)), current=replace(measured.current, sources=("*.rs",)))
            windows_source = replace(source, context=tuple({**context, "phase-source-case-sensitive": "false"}.items()))
            _validate_phase_identity(windows_source, modeled, phase)
            with pytest.raises(ValueError, match="inventory differs"):
                _validate_phase_identity(replace(source, context=tuple({**context, "phase-source-case-sensitive": "true"}.items())), modeled, phase)
        validate_run_policy(evidence, selected, release=True)

    def test_committed_publisher_evidence_reuses_one_acquisition_and_preserves_history(self, subtests):
        captured = self.publish_candidate(capture=partial(self.capture, subtests=subtests))
        policy = captured.policy
        accepted = captured.accepted
        receipt = json.loads(self.publication_receipt)
        run_directory = f"docs/performance-runs/runs/{policy.identity}"
        assert {name: output["role"] for name, output in receipt["outputs"].items()} == {
            f"{run_directory}/run.json": "payload",
            f"{run_directory}/evidence.json": "envelope",
            f"{run_directory}/report.md": "report",
            "docs/performance.md": "current",
            "docs/performance-runs/index.json": "index",
            "docs/performance-runs/latest.json": "latest",
            "docs/performance-runs/README.md": "history",
        }
        for name, raw in zip(("run.json", "evidence.json"), self.original_evidence_bytes, strict=True):
            assert (self.root / run_directory / name).read_bytes() == raw
        for name, output in receipt["outputs"].items():
            raw = (self.root / name).read_bytes()
            assert (output["sha256"], output["size"], output["executable"]) == (hashlib.sha256(raw).hexdigest(), len(raw), False)
        assert json.loads(accepted)["binding"]["publication_sha256"] == self.publication_digest
        assert receipt["identity"] == run_identity(captured.evidence)
        for name, data in self.prior_history.items():
            assert (self.root / name).read_bytes() == data
        for name, data in (("policy.json", serialize_candidate_policy(policy)), ("accepted.json", accepted)):
            (self.root / name).write_bytes(data)
        cli = ["--root", str(self.root), "release", "evidence", "archive"]
        assertions = ["--policy", "policy.json", "--acceptance", "accepted.json"]
        derive = [*cli, "derive", *assertions, "--payload", "run.json", "--manifest", "evidence.json", "--output", "cli-release.tar.gz"]
        verify = [*cli, "verify", *assertions, "--archive", "cli-release.tar.gz"]
        with substitute("research_repo_tools.dependency_provenance.check_release_dependencies", raises(AssertionError("archive operations are offline"))):
            assert main(derive) == 0
            assert main(verify) == 0
            archive_path = self.root / "cli-release.tar.gz"
            archive_bytes = archive_path.read_bytes()
            assert hashlib.sha256(archive_bytes).hexdigest() == json.loads(accepted)["archive_sha256"]
            assert main(derive) == 0
            assert archive_path.read_bytes() == archive_bytes
            archive_path.write_bytes(archive_bytes + b"changed")
            assert main(verify) != 0
            assert main(derive) != 0
            assert archive_path.read_bytes() == archive_bytes + b"changed"
        for _ in range(2):
            assert captured.verify(expected=accepted) == accepted
            assert captured.provider.calls[-1].kwargs["expected"] == deterministic_json(json.loads(accepted)["native"])
            # A rendering retry uses the existing publisher and retained
            # history, never captures a replacement trusted receipt.
            assert publish_publication(load_run_report_plan(self.root, "report.toml")) == ()
            publish_publication(plan_candidate_archive(self.root, "run.json", "evidence.json", "policy.json", "accepted.json", "release.tar.gz"))
            retained = verify_candidate_archive(self.root / "release.tar.gz", policy, accepted)
            assert serialize_evidence(retained) == self.original_evidence_bytes
            with tarfile.open(self.root / "release.tar.gz", "r:gz") as archive:
                for name, raw in zip(("run.json", "evidence.json"), self.original_evidence_bytes, strict=True):
                    member = archive.extractfile(f"evidence/{name}")
                    assert member is not None
                    assert member.read() == raw
        for name, data in self.prior_history.items():
            assert (self.root / name).read_bytes() == data
        assert self.log.read_bytes() == self.acquisition_log

    def test_candidate_publication_public_annotations_resolve_at_runtime(self):
        hints = get_type_hints(plan_candidate_publication)
        assert hints["policy"] is CandidatePolicy
        assert hints["root"] is Path
        assert hints["acquisition_sha256"] is str

    def test_publication_receipt_parses_before_checkout_or_provider_effects(self, published, subtests):
        provider = published.provider
        changes = (
            ("schema", lambda d: d.update(schema="unknown"), "differs from independent acquisition"),
            ("extra field", lambda d: d.update(extra="unknown"), "publication receipt fields"),
            ("missing outputs", lambda d: d.pop("outputs"), "publication receipt fields"),
            ("configuration type", lambda d: d.update(configuration=42), "configuration must be UTF-8 text"),
            ("prior type", lambda d: d.update(prior=[]), "original publication inputs must be a JSON object"),
            ("publisher", lambda d: d.update(publisher={"name": "other", "version": "1"}), "unsupported generated-evidence publisher"),
            ("boolean size", lambda d: d["outputs"]["docs/performance.md"].update(size=True), "invalid generated output role, size or mode"),
            ("executable", lambda d: d["outputs"]["docs/performance.md"].update(executable=True), "invalid generated output role, size or mode"),
            ("digest", lambda d: d["outputs"]["docs/performance.md"].update(sha256="bad"), "generated output digest must be a lowercase SHA-256"),
        )
        for scenario, change, diagnostic in changes:
            document = json.loads(self.publication_receipt)
            change(document)
            payload = deterministic_json(document)
            provider.calls.clear()
            with (
                subtests.test(scenario=scenario),
                substitute("research_repo_tools.candidate_reuse.require_release_checkout", raises(AssertionError("not parsed"))),
                pytest.raises(ValueError, match=diagnostic),
            ):
                published.verify(publication_receipt=payload, publication_sha256=hashlib.sha256(payload).hexdigest())
            assert not provider.calls
        mutable_receipt: Any = bytearray(self.publication_receipt)
        with (
            substitute("research_repo_tools.candidate_reuse.require_release_checkout", raises(AssertionError("mutable receipt reached checkout"))),
            pytest.raises(TypeError, match="immutable bytes"),
        ):
            published.verify(publication_receipt=mutable_receipt)
        assert not provider.calls

    def test_committed_candidate_cli_summary_uses_frozen_verification_without_acquisition(self, published):
        policy = published.policy
        accepted = published.accepted
        (self.root / "policy.json").write_bytes(serialize_candidate_policy(policy))
        (self.root / "publication.json").write_bytes(self.publication_receipt)
        args = [*self.write_candidate_command(policy), "--publication-receipt", "publication.json", "--publication-sha256", self.publication_digest]
        with (
            substitute("research_repo_tools.release_interfaces.require_release_checkout", returns(None)),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as diagnostic,
        ):
            assert main([*args, "--output", "step-two.json", "--format", "summary"]) == 0
            assert (self.root / "step-two.json").read_bytes() == accepted
            for expected in (policy.identity, "c" * 40, "b" * 40, "Benchmark evidence: passed", "Acquisition owner: local", "7 exact publisher outputs"):
                assert expected in output.getvalue()
            output.seek(0)
            output.truncate()
            assert main([*args, "--output", "approval.json", "--acceptance", "step-two.json", "--format", "json"]) == 0
            assert output.getvalue().encode() == accepted
            assert (self.root / "approval.json").read_bytes() == accepted
            assert serialize_evidence(published.evidence)[1] == (self.root / "evidence.json").read_bytes()
            assert diagnostic.getvalue() == ""
            (self.root / "policy.json").write_bytes(serialize_candidate_policy(replace(policy, commit=None)))
            from research_repo_tools.dependency_provenance import check_release_dependencies

            with substitute("research_repo_tools.dependency_provenance.check_release_dependencies", Recorder(check_release_dependencies)) as checks:
                finalize = ["--commit", policy.commit, "--policy-output", "final-policy.json", "--native-output", "native.json"]
                assert main([*args, *finalize, "--output", "pending-accepted.json"]) == 0
            assert len(checks.calls) == 2
            assert (self.root / "pending-accepted.json").read_bytes() == accepted
            assert (self.root / "final-policy.json").read_bytes() == serialize_candidate_policy(policy)
            assert json.loads((self.root / "native.json").read_bytes()) == json.loads(accepted)["native"]
            assert parse_candidate_policy((self.root / "policy.json").read_bytes()).commit is None

    def test_release_workflow_reuses_the_original_benchmark_and_native_selection(self, subtests):
        from research_repo_tools import config, release_workflow
        from research_repo_tools.release_backup import handoff_directory
        from tests.fixtures.release_evidence import interface_policy

        self.root /= "release checkout"
        self.root.mkdir()

        published = self.publish_candidate()
        policy = published.policy
        accepted = published.accepted
        tag, commit = policy.tag, policy.commit
        assert commit is not None
        with tempfile.TemporaryDirectory() as outside:
            state = handoff_directory(self.root, policy.repository, tag) / commit
            owner = Path(outside).resolve() / "retained acquisition"
            owner.mkdir()
            (state / "evidence").mkdir(parents=True)
            tooling = self.root / "tooling"
            tooling.mkdir(exist_ok=True)
            (tooling / "release-workflow.toml").write_bytes(
                b'schema=1\nnative-policy="evidence.toml"\nbenchmark-asset="fixture-{tag}.tar.gz"\nbenchmark-workflow="release-benchmarks.yml"\n'
            )
            interface_policy(self.root, NATIVE_POLICY)
            for name in ("run.json", "evidence.json"):
                (owner / name).write_bytes((self.root / name).read_bytes())
            (owner / "policy.json").write_bytes(serialize_candidate_policy(replace(policy, commit=None)))
            (owner / "acquisition.sha256").write_bytes(acquisition_assertion_digest(policy).encode("ascii"))
            (owner / "publication.json").write_bytes(self.publication_receipt)
            (owner / "publication.sha256").write_bytes(self.publication_digest.encode("ascii"))
            selection = deterministic_json(json.loads(accepted)["native"])
            (state / "evidence/selection.json").write_bytes(selection)
            settings = config.parse(
                {
                    "publishing": {
                        "package": NATIVE_POLICY.package,
                        "registry": "crates-io",
                        "repository": policy.repository,
                        "required-checks": [{"name": "native", "app-id": 15368}],
                    }
                },
                root=self.root,
            )
            with (
                temporary_mapping(os.environ, {"RRT_RELEASE_ACQUISITION": str(owner)}),
                substitute("research_repo_tools.release_workflow._released_workflow_policy", returns((tooling / "release-workflow.toml").read_bytes())),
                substitute("research_repo_tools.release_interfaces.require_release_checkout", returns(None)),
                substitute(
                    "research_repo_tools.release_publishing._api",
                    returns(
                        [
                            {
                                "total_count": 1,
                                "check_runs": [
                                    {"id": 33, "head_sha": commit, "name": "native", "app": {"id": 15368}, "status": "completed", "conclusion": "success"}
                                ],
                            }
                        ]
                    ),
                ),
            ):
                with (
                    attribute(release_workflow, "_release_head", returns(commit)),
                    attribute(release_workflow, "require_release_checkout", Recorder()) as checked,
                    redirect_stdout(io.StringIO()) as output,
                ):
                    release_workflow.run_workflow(settings, parser().parse_args(["release", "workflow", "preflight"]))
                assert checked.calls == [expected_call(self.root, commit)]
                preflight = json.loads(output.getvalue())
                assert (preflight["identity"], preflight["commit"]) == (policy.identity, commit)
                assert preflight["changed_paths"] == json.loads(accepted)["binding"]["changed"]
                with pytest.raises(ValueError, match="accept the benchmark acquisition"):
                    release_workflow.accept_benchmarks(settings, tag, commit, selection, require_saved=True)
                different = json.loads(selection)
                different["run"]["run_attempt"] += 1
                different["artifact"]["id"] += 1
                for saved, diagnostic in ((False, "already contains different evidence"), (True, "native selection, acquisition, or archive changed")):
                    with subtests.test(saved=saved):
                        published.provider.action = returns(deterministic_json(different))
                        with pytest.raises(ValueError, match=diagnostic):
                            release_workflow.accept_benchmarks(settings, tag, commit, selection, require_saved=saved)
                        assert (state / "evidence/selection.json").read_bytes() == selection
                        assert not (state / "revalidated.json").exists()
                        if saved:
                            assert (state / "acceptance.json").read_bytes() == accepted
                        else:
                            assert not (state / "acceptance.json").exists()
                            assert not (state / "policy.json").exists()
                        published.provider.action = returns(selection)
                        release_workflow.accept_benchmarks(settings, tag, commit, selection, require_saved=saved)
                # A new release shell can find the moved, original evidence with
                # no remembered override or explicit owner argument.
                owner.rename(state.parent / "acquisition")
                del os.environ["RRT_RELEASE_ACQUISITION"]
                release_workflow.accept_benchmarks(settings, tag, commit, selection, require_saved=True)
                assert (state / "revalidated.json").read_bytes() == accepted
                assert (state / "acceptance.json").read_bytes() == accepted
                files = release_workflow._benchmark_files(settings, state, "fixture-{tag}.tar.gz", tag)
                assert set(files) == {"policy.json", "acceptance.json", f"fixture-{tag}.tar.gz"}
                assert hashlib.sha256(files[f"fixture-{tag}.tar.gz"]).hexdigest() == json.loads(accepted)["archive_sha256"]
                configured = "{package}-{version}-benchmarks.tar.gz"
                rendered = f"{NATIVE_POLICY.package}-{tag.removeprefix('v')}-benchmarks.tar.gz"
                versioned_files = release_workflow._benchmark_files(settings, state, configured, tag)
                assert set(versioned_files) == {"policy.json", "acceptance.json", rendered}
                assert versioned_files[rendered] == files[f"fixture-{tag}.tar.gz"]
                reviewed_digest = state / "reviewed.sha256"
                reviewed_digest.write_bytes(b"original transfer digest\n")
                renamed = release_workflow._benchmark_files(settings, state, reviewed_digest.name, tag)
                assert renamed[reviewed_digest.name] == files[f"fixture-{tag}.tar.gz"]
                assert reviewed_digest.read_bytes() == b"original transfer digest\n"

    @pytest.fixture
    def retain(self, published):
        """Check every successful retention against the independent candidate and its companion outputs."""
        from research_repo_tools.candidate_reuse import retain_candidate_release

        accepted = published.accepted

        def run(output, *, verify_acceptance=None):
            destination = output / "acceptance.json"
            policy_output = output / "policy.json"
            native_output = output / "native.json"
            result = retain_candidate_release(
                self.root,
                published.evidence,
                published.policy,
                NATIVE_POLICY,
                lambda endpoint: {},
                destination=destination,
                policy_output=policy_output,
                native_output=native_output,
                **self.proof,
                verify_acceptance=verify_acceptance,
            )
            assert result == accepted
            assert destination.read_bytes() == accepted
            assert policy_output.read_bytes() == serialize_candidate_policy(published.policy)
            assert json.loads(native_output.read_bytes()) == json.loads(accepted)["native"]

        return run

    def test_candidate_retention_rejects_linked_output_before_writing(self, retain):
        directory = self.root / "retained"
        target = self.root / "external"
        target.mkdir()
        link_directory(directory, target)
        with pytest.raises(ValueError, match="regular destinations without links"):
            retain(directory)
        assert not tuple(target.iterdir())

    def test_candidate_retention_uses_two_fresh_checks_and_preserves_originals_on_failure(self, retain):
        from research_repo_tools.dependency_provenance import check_release_dependencies

        directory = self.root / "retained space"
        with substitute("research_repo_tools.dependency_provenance.check_release_dependencies", Recorder(check_release_dependencies)) as checks:
            retain(directory)
        assert len(checks.calls) == 2
        before = snapshot(directory)
        calls = []

        def changed_registry(*args, **kwargs):
            calls.append(None)
            if len(calls) == 2:
                raise ValueError("published Cargo package identity differs or is yanked")
            return check_release_dependencies(*args, **kwargs)

        with (
            substitute("research_repo_tools.dependency_provenance.check_release_dependencies", changed_registry),
            pytest.raises(ValueError, match="yanked"),
        ):
            retain(directory)
        assert len(calls) == 2
        assert snapshot(directory) == before
        policy_output = directory / "policy.json"
        policy_output.write_bytes(b"conflicting original")
        with pytest.raises(ValueError, match="different evidence"):
            retain(directory)
        assert (directory / "acceptance.json").read_bytes() == before["acceptance.json"]
        assert policy_output.read_bytes() == b"conflicting original"

    def test_candidate_retention_rechecks_attachment_after_final_dependency_guard(self, retain, published, subtests):
        from research_repo_tools.dependency_provenance import check_release_dependencies

        directory = self.root / "retained"
        attachment = self.root / "attachment.json"
        attachment.write_bytes(b"original")
        phases = []
        change_attachment = False

        def dependencies(*args, **kwargs):
            result = check_release_dependencies(*args, **kwargs)
            phases.append("dependencies")
            if change_attachment and phases.count("dependencies") == 2:
                attachment.write_bytes(b"changed")
            return result

        def verify_attachment(payload):
            assert payload == published.accepted
            phases.append("attachment")
            if attachment.read_bytes() != b"original":
                raise ValueError("attachment changed")

        with substitute("research_repo_tools.dependency_provenance.check_release_dependencies", dependencies):
            retain(directory, verify_acceptance=verify_attachment)
            assert phases == ["dependencies", "attachment", "dependencies", "attachment"]
            change_attachment = True
            for existing, output in ((True, directory), (False, self.root / "fresh")):
                with subtests.test(existing=existing):
                    assert output.exists() == existing
                    before = snapshot(output) if existing else {}
                    attachment.write_bytes(b"original")
                    phases.clear()
                    with pytest.raises(ValueError, match="attachment changed"):
                        retain(output=output, verify_acceptance=verify_attachment)
                    assert phases == ["dependencies", "attachment", "dependencies", "attachment"]
                    assert output.exists() == existing
                    assert snapshot(output) == before

    def test_candidate_retention_checks_handoff_again_after_final_dependency_guard(self, published):
        from research_repo_tools.candidate_reuse import retain_candidate_release
        from research_repo_tools.dependency_provenance import check_release_dependencies

        destination = self.root / "guarded acceptance.json"
        source = self.root / "external handoff.json"
        source.write_bytes(b"original")
        calls = []

        def dependencies(*args, **kwargs):
            calls.append(None)
            result = check_release_dependencies(*args, **kwargs)
            if len(calls) == 2:
                source.write_bytes(b"changed")
            return result

        def unchanged():
            if source.read_bytes() != b"original":
                raise ValueError("handoff changed")

        with (
            substitute("research_repo_tools.dependency_provenance.check_release_dependencies", dependencies),
            pytest.raises(ValueError, match="handoff changed"),
        ):
            retain_candidate_release(
                self.root,
                published.evidence,
                published.policy,
                NATIVE_POLICY,
                lambda endpoint: {},
                destination=destination,
                verify_inputs=unchanged,
                **self.proof,
            )
        assert not destination.exists()

    @contextmanager
    def changed_tree(self, changes):
        """Apply the same edits to the checkout and its modeled commit, then restore both."""
        files = self.revisions["final"].copy()
        with ExitStack() as stack:
            for name, data in changes.items():
                path = self.root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.exists():
                    stack.callback(path.write_bytes, path.read_bytes())
                else:
                    stack.callback(path.unlink, missing_ok=True)
                if data is None:
                    del files[name]
                    path.unlink()
                else:
                    files[name] = data
                    path.write_bytes(data)
            stack.enter_context(substitute("research_repo_tools.source_exports._git", git_model({**self.revisions, "final": files})))
            stack.enter_context(substitute("research_repo_tools.source_exports.select_files", returns(tuple(sorted(files)))))
            yield

    def test_offline_candidate_preflight_binds_original_evidence_and_lists_source_changes(self, published, resources, subtests):
        from research_repo_tools.candidate_reuse import preflight_candidate_release

        policy = published.policy
        pending = replace(policy, commit=None)
        assert policy.commit is not None
        owner = Path(resources.enter_context(tempfile.TemporaryDirectory())).resolve()
        payload, manifest = serialize_evidence(published.evidence)
        originals = {
            "run.json": payload,
            "evidence.json": manifest,
            "policy.json": serialize_candidate_policy(pending),
            "publication.json": self.publication_receipt,
        }
        for name, data in originals.items():
            (owner / name).write_bytes(data)
        assertion = acquisition_assertion_digest(pending)
        assert assertion == self.proof["acquisition_sha256"]
        command = ["--root", str(self.root), "release", "evidence", "candidate-preflight", "--checkout", str(self.root), "--commit", policy.commit]
        command.extend(["--payload", str(owner / "run.json"), "--manifest", str(owner / "evidence.json"), "--policy", str(owner / "policy.json")])
        command.extend(
            ["--publication-receipt", str(owner / "publication.json"), "--publication-sha256", self.publication_digest, "--acquisition-sha256", assertion]
        )
        published.provider.calls.clear()
        resources.enter_context(substitute("research_repo_tools.dependency_provenance.check_release_dependencies", raises(AssertionError("offline"))))
        resources.enter_context(substitute("research_repo_tools.release_validation.api", raises(AssertionError("offline"))))
        result = preflight_candidate_release(self.root, published.evidence, pending, commit=policy.commit, **self.proof)
        assert list(result.changed_paths) == json.loads(published.accepted)["binding"]["changed"]
        with redirect_stdout(io.StringIO()) as output:
            assert main(command) == 0
        assert json.loads(output.getvalue()) == {
            "schema": "research-repo-tools/candidate-preflight/v1",
            "commit": policy.commit,
            "identity": policy.identity,
            "changed_paths": list(result.changed_paths),
        }
        with redirect_stderr(io.StringIO()) as errors:
            assert main([*command[:-1], "0" * 64]) == 1
        assert "trusted Step 1 handoff" in errors.getvalue()
        for name in ("run.json", "evidence.json", "publication.json"):
            (owner / name).write_bytes(originals[name] + b"!")
            with subtests.test(name=name), redirect_stderr(io.StringIO()):
                assert main(command) == 1
            (owner / name).write_bytes(originals[name])
        publication = json.loads(self.publication_receipt)
        raw_path = f"{publication['archive']}/runs/{policy.identity}/run.json"
        for changes, diagnostic in (
            ({"bench.py": b"edited", "rumdl.toml": b"added"}, "undeclared"),
            ({"revision": b"changed source", "input-shared.json": b"[]", ".gitleaks.toml": b"[extend]\nuseDefault = true\n"}, "undeclared"),
            ({"docs/performance.md": b"edited"}, "generated output"),
            ({raw_path: self.revisions["final"][raw_path] + b" "}, "generated output"),
        ):
            with self.changed_tree(changes), redirect_stderr(io.StringIO()) as errors:
                assert main(command) == 1
                assert diagnostic in errors.getvalue()
                for name in changes:
                    assert name in errors.getvalue()
        assert {p.name: p.read_bytes() for p in owner.iterdir()} == originals
        assert not published.provider.calls

    def test_committed_evidence_rejects_tampering_inputs_history_indexes_and_approval_drift(self, published, subtests):
        provider = published.provider
        verify = partial(published.verify, expected=published.accepted)
        generated = json.loads(self.publication_receipt)["outputs"]
        generated_diagnostic = "committed generated output differs from trusted publication"
        undeclared_diagnostic = "performance-relevant or undeclared final-tree differences"
        # Keep both malformed and valid Cargo edits. Only valid manifests reach the final-tree guard.
        damages = [
            *((name, self.revisions["final"][name] + b" ", generated_diagnostic) for name in generated),
            *((name, b"changed", undeclared_diagnostic) for name in ("bench.py", "input-shared.json", "report.toml", "revision")),
            ("Cargo.toml", b"changed", "release dependency provenance: Expected '='"),
            ("Cargo.toml", self.revisions["final"]["Cargo.toml"] + b"\n# changed\n", undeclared_diagnostic),
            *((name, b"changed history", "historical benchmark run bytes or modes changed") for name in self.prior_history),
            ("docs/performance-runs/unapproved.json", b"{}", undeclared_diagnostic),
            ("docs/Performance-Runs/extra.json", b"{}", "portable directory aliases"),
            ("docs/performance-runs/runs/unindexed/report.md", b"unindexed report", undeclared_diagnostic),
            ("docs/performance.md", None, generated_diagnostic),
        ]
        for name, data, diagnostic in damages:
            with subtests.test(path=name), self.changed_tree({name: data}):
                provider.calls.clear()
                damaged_tree = snapshot(self.root)
                with pytest.raises(ValueError, match=diagnostic):
                    verify()
                assert not provider.calls
                assert snapshot(self.root) == damaged_tree
        for changes, diagnostic in (
            ({"publication_receipt": self.publication_receipt + b" "}, "publication receipt differs from trusted Step 1"),
            ({"publication_sha256": "0" * 64}, "publication receipt differs from trusted Step 1"),
            ({"publication_receipt": None}, "requires a publication receipt and independently trusted"),
        ):
            with subtests.test(changes=changes), pytest.raises(ValueError, match=diagnostic):
                verify(**changes)
        # Even a newly asserted digest cannot turn an arbitrary JSON path
        # into a supported publisher role or redefine its configuration.
        forged = json.loads(self.publication_receipt)
        forged["outputs"]["tooling/settings.json"] = next(iter(forged["outputs"].values()))
        data = deterministic_json(forged)
        with pytest.raises(ValueError, match="generated outputs fields"):
            verify(publication_receipt=data, publication_sha256=hashlib.sha256(data).hexdigest())
        assert not provider.calls
        # Every rejected case leaves the original approved state usable.
        assert verify() == published.accepted
        provider.action = returns(deterministic_json({"artifact": {"id": 124}, "commit": "c" * 40}))
        with pytest.raises(ValueError, match="approved"):
            verify()

    def test_committed_evidence_native_commit_and_merge(self, published, git_mutations_allowed):
        self._check_native_merge(published)

    def test_secret_scans_reuse_acquired_trials_before_preflight_and_after_merge(self, git_mutations_allowed):
        from research_repo_tools import config, security
        from tests.fixtures.gitleaks import TUKEY, pinned_gitleaks

        binary = pinned_gitleaks()
        for tree in self.revisions.values():
            tree["bench.py"] = tree["bench.py"].replace(rb"[1, 2, 3, 4]\r\n", TUKEY)
        published = self.publish_candidate()
        payload = published.evidence.payload
        encoded = base64.b64encode(TUKEY)
        # Both phase-complete and suite-complete copies must match the embedded original.
        assert payload.count(encoded) == 8
        assert all(trial.payload.count(encoded) == 2 for trial in parse_scheduled_run(published.evidence).trials)
        (prior,) = (path for path in self.prior_history if path.endswith("/run.json"))
        assert published.policy.identity not in prior
        output = self.root / "scan"

        def scan(checkout):
            settings = config.Config(root=checkout)
            with attribute(security, "_binary", returns((binary, dict(os.environ)))):
                assert security.scan_secrets(settings, output=str(output), include_verified_tukey=True) == 1
                for scope in ("history", "working"):
                    findings = json.loads((output / f"gitleaks-{scope}.json").read_bytes())
                    assert any(item["File"] == prior for item in findings)
                    current = [item for item in findings if published.policy.identity in item["File"]]
                    assert sum(item["Tags"] == [] for item in current) >= 8
                    if scope == "history" and payload.isascii():
                        assert sum("decoded:base64" in item["Tags"] for item in current) >= 4
                assert security.scan_secrets(settings, output=str(output)) == 0
            assert all((checkout / path).read_bytes() == data for path, data in self.revisions["final"].items())

        self._check_native_merge(published, scan=scan)

    def test_substituted_trial_cannot_authorize_tukey_exceptions(self, published):
        from research_repo_tools._criterion_secrets import verified_tukey_matches
        from research_repo_tools.complete_runs import _run_digest

        payload = published.evidence.payload
        path = f"docs/performance-runs/runs/{published.policy.identity}/run.json"
        matches = verified_tukey_matches(self.root, "", path)
        assert any(embedded for contexts in matches.values() for embedded, _ in contexts)
        document = json.loads(payload)
        trial = document["trials"][0]
        original = base64.b64decode(trial["payload"], validate=True)
        sample = json.loads(original)["units"][0]["observations"]["current"]["sample"]
        value = sample["cases"][0]["raw_files"]["tukey.json"].encode()
        substitute = original.replace(value, base64.b64encode(b'["synthetic credential",2,3,4]'))
        assert substitute != original
        trial["payload"] = base64.b64encode(substitute).decode("ascii")
        # A new, internally consistent outer checksum and path do not repair the trial.
        forged, envelope = serialize_evidence(replace(published.evidence, payload=deterministic_json(document)))
        directory = f"docs/performance-runs/runs/{_run_digest(forged, envelope)}"
        (self.root / directory).mkdir()
        (self.root / directory / "run.json").write_bytes(forged)
        (self.root / directory / "evidence.json").write_bytes(envelope)
        assert verified_tukey_matches(self.root, "", f"{directory}/run.json") == {}

    def _check_native_merge(self, published, *, scan=None):
        from research_repo_tools.candidate_reuse import preflight_candidate_release
        from research_repo_tools.selection import select_files

        evidence, policy = published.evidence, published.policy
        checkout = self.root / "native merge café"
        checkout.mkdir()
        git = partial(fixture_git, checkout)

        def write_tree(files):
            for name, data in files.items():
                path = checkout / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)

        git("init", "--template=", "-b", "main")
        write_tree(self.acquisition_tree)
        commit_fixture_tree(checkout, "original source and history")
        git("switch", "-c", "test/release-preparation")
        write_tree(self.revisions["final"])
        commit_fixture_tree(checkout, "generated evidence and reports")
        preparation = fixture_git_text(checkout, "rev-parse", "HEAD")
        if scan is not None:
            scan(checkout)
        with (
            substitute("research_repo_tools.source_exports._git", original_git_query),
            substitute("research_repo_tools.source_exports.select_files", select_files),
            substitute("research_repo_tools.candidate_reuse.require_release_checkout", require_release_checkout),
        ):
            pending = replace(policy, commit=None)
            assert acquisition_assertion_digest(pending) == self.proof["acquisition_sha256"]
            assert preflight_candidate_release(checkout, evidence, pending, commit=preparation, **self.proof).commit == preparation
            readme = checkout / "README.md"
            readme.write_bytes(self.revisions["final"]["README.md"] + b"edited")
            with pytest.raises(ValueError, match="dirty"):
                preflight_candidate_release(checkout, evidence, pending, commit=preparation, **self.proof)
            readme.write_bytes(self.revisions["final"]["README.md"])
            git("switch", "main")
            git("merge", "--no-ff", "test/release-preparation", "-m", "merge release outputs")
            final = fixture_git_text(checkout, "rev-parse", "HEAD")
            if scan is not None:
                scan(checkout)
            policy = replace(policy, commit=final)
            published.provider.action = returns(deterministic_json({"artifact": {"id": 123}, "commit": final}))
            accepted = published.verify(root=checkout, policy=policy)
            assert json.loads(accepted)["binding"]["final"]["revision"] == final
        assert self.log.read_bytes() == self.acquisition_log

    def test_publication_capture_rejects_changed_original_history_and_self_derived_evidence(self, published):
        policy = published.policy
        # Restore the exact pre-promotion output states from the independently
        # captured original tree, while keeping the acquired scratch bytes.
        for name, prior in self.prior_publication.items():
            path = self.root / name
            if prior is None:
                path.unlink()
            else:
                path.write_bytes(prior)
        history_index = self.root / "docs/performance-runs/README.md"
        original_index = history_index.read_bytes()
        history_index.write_bytes(original_index + b"altered original history\r\n")
        # Even structurally valid history must retain the acquisition tree's
        # original bytes; it cannot become a new trusted publication baseline.
        with pytest.raises(ValueError, match="publication input"):
            plan_candidate_publication(self.root, "run.json", "evidence.json", policy, acquisition_sha256=acquisition_assertion_digest(policy))
        history_index.write_bytes(original_index)
        with pytest.raises(ValueError, match="trusted Step 1"):
            plan_candidate_publication(self.root, "run.json", "evidence.json", policy, acquisition_sha256="0" * 64)
        payload, _ = self.original_evidence_bytes
        (self.root / "run.json").write_bytes(payload + b" ")
        with pytest.raises(ValueError, match="payload does not match its recorded SHA-256 digest"):
            plan_candidate_publication(self.root, "run.json", "evidence.json", policy, acquisition_sha256=acquisition_assertion_digest(policy))
        (self.root / "run.json").write_bytes(payload)
        before = snapshot(self.root)
        _, receipt = plan_candidate_publication(self.root, "run.json", "evidence.json", policy, acquisition_sha256=acquisition_assertion_digest(policy))
        assert receipt == self.publication_receipt
        assert snapshot(self.root) == before

    def test_candidate_assertions_remain_frozen_after_caller_mutates_observations(self, candidate):
        original = candidate.policy
        observations = [list(item) for item in original.observations]
        policy = replace(original, observations=observations)
        retained = serialize_candidate_policy(policy)
        digest = acquisition_assertion_digest(policy)
        observations[0][0] = 0
        observations[0][2] = "invalid phase"
        observations.clear()
        assert serialize_candidate_policy(policy) == retained
        assert acquisition_assertion_digest(policy) == digest
        assert policy.observations == original.observations

    def test_candidate_requires_final_commit_before_release_or_archive_operations(self, candidate):
        pending = replace(candidate.policy, commit=None)
        candidate.provider.calls.clear()
        with pytest.raises(ValueError, match="selected final commit"):
            candidate.verify(policy=pending, acquisition_sha256=acquisition_assertion_digest(pending))
        with pytest.raises(ValueError, match="selected final commit"):
            verify_candidate_archive(self.root / "not-opened.tar.gz", pending, candidate.accepted)
        assert not candidate.provider.calls

    def test_candidate_public_api_rejects_staged_changes_with_clean_working_bytes(self, candidate, git_mutations_allowed):
        policy = candidate.policy
        checkout = self.root / "index-checkout"
        checkout.mkdir()

        git = partial(fixture_git, checkout)
        git("init", "--template=")
        tracked = checkout / "source.txt"
        tracked.write_bytes(b"original\r\n")
        git("add", "source.txt")
        git("commit", "-m", "fixture")
        policy = replace(policy, commit=fixture_git_text(checkout, "rev-parse", "HEAD"))
        tracked.write_bytes(b"staged\r\n")
        git("add", "source.txt")
        tracked.write_bytes(b"original\r\n")
        assert git("diff", "HEAD", "--", "source.txt") == b""
        assert git("diff", "--cached", "--", "source.txt")
        candidate.provider.calls.clear()
        with (
            substitute("research_repo_tools.candidate_reuse.require_release_checkout", require_release_checkout),
            pytest.raises(ValueError, match="checkout is dirty"),
        ):
            candidate.verify(root=checkout, policy=policy, acquisition_sha256=acquisition_assertion_digest(policy))
        assert not candidate.provider.calls

    def test_candidate_rechecks_checkout_after_native_verification(self, candidate):
        candidate.provider.calls.clear()
        self.checkout_guard.action = scripted([None, ValueError("checkout changed during verification")])
        with pytest.raises(ValueError, match="checkout changed"):
            candidate.verify()
        assert len(candidate.provider.calls) == 1

    def test_checkout_free_python_benchmark_matches_both_accepted_distributions(self, candidate, resources, subtests):
        from research_repo_tools.release_assets import GitHubRelease, serialize_release_target
        from research_repo_tools.release_evidence import PythonDistributionPolicy, PythonEvidencePolicy
        from research_repo_tools.release_staging import staged_inventory
        from tests.fixtures.archives import fixture_wheel
        from tests.fixtures.release_evidence import interface_policy

        policy = candidate.policy
        accepted = candidate.accepted
        assert policy.commit is not None
        target = ReleaseTarget(policy.repository, policy.tag, 17, policy.commit, policy.tag)
        workspace = Path(resources.enter_context(tempfile.TemporaryDirectory())).resolve()
        version = target.tag[1:]
        metadata = f"Metadata-Version: 2.4\nName: fixture\nVersion: {version}\n".encode()
        sdist = io.BytesIO()
        with tarfile.open(fileobj=sdist, mode="w:gz") as tar:
            member = tarfile.TarInfo(f"fixture-{version}/PKG-INFO")
            member.size = len(metadata)
            tar.addfile(member, io.BytesIO(metadata))
        files = {f"fixture-{version}-py3-none-any.whl": fixture_wheel("fixture", version, "py3-none-any"), f"fixture-{version}.tar.gz": sdist.getvalue()}
        native = json.loads(accepted)["native"]
        native.update(schema="research-repo-tools/release-selection/v1", files={name: hashlib.sha256(data).hexdigest() for name, data in files.items()})
        native["policy"].update(guarantee="python-distributions")
        accepted = deterministic_json({**json.loads(accepted), "native": native})
        for name, data in zip(
            ("run.json", "evidence.json", "policy.json", "acceptance.json"),
            (*serialize_evidence(candidate.evidence), serialize_candidate_policy(policy), accepted),
            strict=True,
        ):
            (workspace / name).write_bytes(data)
        archive = "benchmark.tar.gz"
        publish_publication(plan_candidate_archive(workspace, "run.json", "evidence.json", "policy.json", "acceptance.json", archive))
        files.update({name: (workspace / name).read_bytes() for name in (archive, "policy.json", "acceptance.json")})
        target_file = workspace / "target.json"
        target_file.write_bytes(serialize_release_target(target))
        event = workspace / "event.json"
        env = dict(
            GITHUB_EVENT_NAME="workflow_dispatch",
            GITHUB_RUN_ATTEMPT="1",
            GITHUB_REPOSITORY=policy.repository,
            GITHUB_SHA=target.commit,
            GITHUB_REF=f"refs/tags/{target.tag}",
            GITHUB_EVENT_PATH=str(event),
        )
        cmd = [
            "--root",
            str(workspace),
            "release",
            "workflow",
            "check-python-benchmark",
            "--target",
            target_file.name,
            "--package",
            "fixture",
            "--benchmark-asset",
            archive,
            "--repository",
            target.repository,
            "--preflight-attempt",
            "1",
        ]

        def observe(payloads, *, replacement=False, wrong_digest=False, command=cmd):
            assets = {name: dict(id=i, size=len(data), sha256=hashlib.sha256(data).hexdigest()) for i, (name, data) in enumerate(payloads.items(), 10)}
            transfer = deterministic_json(
                dict(
                    schema="research-repo-tools/release-asset-batch/v1",
                    state="complete",
                    dependencies_sha256="0" * 64,
                    target=json.loads(target_file.read_bytes()),
                    assets=assets,
                    inputs={n: {"size": a["size"], "sha256": a["sha256"]} for n, a in assets.items()},
                )
            )
            digest = hashlib.sha256(transfer).hexdigest()
            inventory = staged_inventory(target, transfer, digest)
            assert inventory == {(n, a["id"], a["size"], a["sha256"]) for n, a in assets.items()}
            live = tuple((n, i + int(replacement), size, hashed) for n, i, size, hashed in inventory)
            release = GitHubRelease(
                target.repository,
                target.tag,
                target.release_id,
                True,
                False,
                False,
                live,
                title=target.tag,
                asset_states=tuple((i, "uploaded") for _, i, _, _ in live),
            )
            event.write_bytes(
                deterministic_json({"inputs": {"tag": target.tag, "transfer": transfer.decode(), "digest": "f" * 64 if wrong_digest else digest}})
            )
            by_id = {a["id"]: payloads[n] for n, a in assets.items()}
            with (
                substitute("research_repo_tools.release_assets._remote_commit", returns(target.commit)),
                substitute("research_repo_tools.release_assets._release_by_id", returns(release)),
                substitute("research_repo_tools.release_staging._download", lambda root, repository, identifier, size: by_id[identifier]),
                redirect_stderr(io.StringIO()) as errors,
            ):
                return main(command), errors.getvalue()

        with temporary_mapping(os.environ, env), chdir(self.root):
            assert observe(files) == (0, "")
            staged = workspace / "staged"
            staged.mkdir()
            for name, data in files.items():
                (staged / name).write_bytes(data)
            publishing = workspace / "pyproject.toml"
            publishing.write_bytes(
                b'[tool.research-repo-tools.publishing]\nregistry="pypi"\npackage="fixture"\nrepository="example/library"\nrequired-checks=[{name="ci",app-id=1}]\n'
            )
            distributions = PythonDistributionPolicy(("fixture-{version}-py3-none-any.whl", "fixture-{version}.tar.gz"))
            python_policy = PythonEvidencePolicy(
                NATIVE_POLICY.validation,
                NATIVE_POLICY.package,
                NATIVE_POLICY.artifact_prefix,
                distributions,
                NATIVE_POLICY.signing_job,
                path_in_vcs=NATIVE_POLICY.path_in_vcs,
            )
            native_config = interface_policy(workspace, python_policy)
            candidate.provider.action = returns(deterministic_json(native))
            workflow = "benchmarks.yml"
            with (
                temporary_mapping(os.environ, {"GITHUB_WORKFLOW_REF": f"{target.repository}/.github/workflows/{workflow}@refs/tags/{target.tag}"}),
                substitute("research_repo_tools.staged_benchmark._configuration", returns({"benchmark-asset": archive, "benchmark-workflow": workflow})),
                substitute("research_repo_tools.staged_benchmark._native_policy_bytes", Recorder(returns(native_config.read_bytes()))) as read_native,
                substitute("research_repo_tools.staged_benchmark._checkout", Recorder()) as checkout,
            ):
                command = ["--root", str(self.root), "--config", str(publishing), "release", "workflow", "check-benchmark", "--directory", str(staged)]
                assert observe(files, command=command) == (0, "")
                assert checkout.calls == [
                    expected_call(self.root, "fixture", version, target.commit, path_in_vcs=python_policy.path_in_vcs, package_kind="python")
                ]
                assert candidate.provider.calls[-1].kwargs["expected"] == deterministic_json(native)
                (staged / "unreviewed.txt").write_bytes(b"extra")
                code, detail = observe(files, command=command)
                assert code == 1
                assert "differs from the full transfer inventory" in detail
                (staged / "unreviewed.txt").unlink()
                publishing.write_bytes(publishing.read_bytes().replace(b'registry="pypi"\n', b""))
                read_native.action = returns(interface_policy(workspace, NATIVE_POLICY).read_bytes())
                code, detail = observe(files, command=command)
                assert code == 1
                assert "staged benchmarks require native Python distributions or independently signed Cargo archive evidence" in detail
            other_package = {**native, "package": {"name": "other", "version": version}}
            code, detail = observe({**files, "acceptance.json": deterministic_json({**json.loads(accepted), "native": other_package})})
            assert code == 1
            assert "expected native Python distribution acceptance for the selected release" in detail
            for option, invalid, diagnostic in (
                ("--package", "bad package", "Python distribution package name"),
                ("--benchmark-asset", "../other.tar.gz", "portable plain filename"),
                ("--benchmark-asset", "missing.tar.gz", "missing from the staged transfer"),
            ):
                invalid_command = cmd.copy()
                invalid_command[cmd.index(option) + 1] = invalid
                with (
                    subtests.test(option=option, invalid=invalid),
                    substitute("research_repo_tools.staged_benchmark.receive_release_assets", Recorder()) as receive,
                    redirect_stdout(io.StringIO()) as out,
                ):
                    code, detail = observe(files, command=invalid_command)
                    assert code == 1
                    assert diagnostic in detail
                    assert out.getvalue() == ""
                    assert not receive.calls
            with temporary_mapping(os.environ, {}), redirect_stdout(io.StringIO()) as out:
                del os.environ["GITHUB_EVENT_PATH"]
                assert observe(files) == (1, "research-repo-tools: release workflow requires GITHUB_EVENT_PATH\n")
                assert out.getvalue() == ""
            for name in native["files"]:
                code, error = observe({**files, name: b"substitute"})
                assert code == 1
                assert "differs from the accepted native distributions" in error
                code, detail = observe({n: data for n, data in files.items() if n != name})
                assert code == 1
                assert "expected exactly the accepted distributions" in detail
            code, detail = observe({**files, "extra.json": b"extra"})
            assert code == 1
            assert "expected exactly the accepted distributions" in detail
            assert observe(files, replacement=True) == (1, "research-repo-tools: release assets differ from the reviewed inventory\n")
            assert observe(files, wrong_digest=True) == (1, "research-repo-tools: staged batch differs from the trusted transfer\n")
            for key, value, diagnostic in (
                ("GITHUB_RUN_ATTEMPT", "2", "preflight attempt or captured draft differs"),
                ("GITHUB_SHA", "d" * 40, "dispatch differs from the approved repository, tag or commit"),
                ("GITHUB_REF", "refs/heads/main", "dispatch differs from the approved repository, tag or commit"),
            ):
                with temporary_mapping(os.environ, {key: value}):
                    code, detail = observe(files)
                    assert code == 1
                    assert diagnostic in detail
        assert self.log.read_bytes() == self.acquisition_log

    @pytest.fixture
    def cargo_policy(self):
        native = NATIVE_POLICY
        return CargoArchivePolicy(native.validation, native.package, native.artifact_prefix, native.signing_job, path_in_vcs=native.path_in_vcs)

    def test_dispatched_published_candidate_verifies_the_original_acquisition_and_signed_crate(self, published, cargo_policy, resources, subtests):
        from research_repo_tools import config
        from research_repo_tools.published_event import verify_published_candidate
        from research_repo_tools.registry import AbsentVersion, RegistryVersion
        from research_repo_tools.release_assets import GitHubRelease, serialize_release_target
        from research_repo_tools.release_evidence import create_evidence_manifest, verify_release_evidence
        from research_repo_tools.release_interfaces import _read_candidate_input, load_published_event_policy
        from tests.fixtures.receipts import Provider as EventProvider
        from tests.fixtures.receipts import TagPushPolicy
        from tests.fixtures.release_evidence import Provider as NativeProvider
        from tests.fixtures.release_evidence import interface_policy

        policy = published.policy
        native = cargo_policy
        assert policy.commit is not None
        version = policy.tag.removeprefix("v")
        checkout = self.root
        owner = Path(resources.enter_context(tempfile.TemporaryDirectory())).resolve()
        target = ReleaseTarget(policy.repository, policy.tag, 17, policy.commit)
        event = EventProvider(
            TagPushPolicy(target.repository, ".github/workflows/publish.yml", "Publish", (("published-release", ("Verify source",)),)), target
        )
        crate = f"{native.package}-{version}.crate"
        tools = {"cargo": "cargo fixture", "rustc": "rustc fixture"}
        with tarfile.open(owner / crate, mode="w:gz") as tar:
            for name, payload in (
                ("Cargo.toml", f'[package]\nname="{native.package}"\nversion="{version}"\n'.encode()),
                (".cargo_vcs_info.json", deterministic_json({"git": {"sha1": target.commit}, "path_in_vcs": ""})),
            ):
                info = tarfile.TarInfo(f"{native.package}-{version}/{name}")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
        producer = NativeProvider(native, commit=target.commit, version=version)
        manifest = create_evidence_manifest(native, version, target.commit, 123, 2, producer.read, archive=owner / crate, tools=tools)
        producer.retain(manifest, (owner / crate).read_bytes())
        # Exercise the installed native verifier against its own signed artifact.
        published.provider.action = verify_release_evidence
        resources.enter_context(substitute("research_repo_tools.release_validation.subprocess.run", producer.execute))
        accepted = published.verify(native_policy=native, read=producer.read)
        write_run(owner, published.evidence)
        (owner / "policy.json").write_bytes(serialize_candidate_policy(policy))
        (owner / "acceptance.json").write_bytes(accepted)
        archive = "benchmark.tar.gz"
        publish_publication(plan_candidate_archive(owner, "run.json", "evidence.json", "policy.json", "acceptance.json", archive))
        payloads = {name: (owner / name).read_bytes() for name in (crate, archive, "policy.json", "acceptance.json")}
        assets = tuple((name, identifier, len(data), hashlib.sha256(data).hexdigest()) for identifier, (name, data) in enumerate(payloads.items(), 10))
        inventory = {name: {"id": identifier, "size": size, "sha256": digest} for name, identifier, size, digest in assets}
        (owner / "target.json").write_bytes(serialize_release_target(target))
        transfer = deterministic_json(
            {
                "schema": "research-repo-tools/release-asset-batch/v1",
                "state": "complete",
                "target": json.loads(serialize_release_target(target)),
                "assets": inventory,
                "inputs": {name: {"size": info["size"], "sha256": info["sha256"]} for name, info in inventory.items()},
                "dependencies_sha256": "d" * 64,
            }
        )
        event.retain_published(acceptance_sha256=inventory["acceptance.json"]["sha256"], crate_sha256=inventory[crate]["sha256"])
        proof = {
            "run": 101,
            "attempt": 1,
            "artifact": 201,
            "digest": event.artifact["digest"],
            "transfer": hashlib.sha256(transfer).hexdigest(),
            "acquisition": acquisition_assertion_digest(policy),
            "publication": self.publication_digest,
            "acceptance": hashlib.sha256(accepted).hexdigest(),
        }
        (owner / "proof.json").write_bytes(deterministic_json(proof))
        (owner / "transfer.json").write_bytes(transfer)
        (owner / "tools.json").write_bytes(deterministic_json(tools))
        interface_policy(owner, native)
        (owner / "event.toml").write_bytes(
            tomli_w.dumps(
                {
                    "schema": 1,
                    "repository": target.repository,
                    "workflow": event.policy.workflow,
                    "workflow-name": "Publish",
                    "benchmark-asset": archive,
                    "jobs": [{"name": "published-release", "steps": ["Verify source"], "runner-labels": ["ubuntu-24.04"]}],
                }
            ).encode()
        )
        (owner / "pyproject.toml").write_bytes(
            tomli_w.dumps(
                {
                    "tool": {
                        "research-repo-tools": {
                            "publishing": {
                                "registry": "crates-io",
                                "package": native.package,
                                "repository": target.repository,
                                "required-checks": [{"name": "ci", "app-id": 1}],
                            }
                        }
                    }
                }
            ).encode()
        )
        release = GitHubRelease(
            target.repository,
            target.tag,
            target.release_id,
            False,
            True,
            False,
            assets,
            asset_states=tuple((identifier, "uploaded") for _, identifier, _, _ in assets),
        )

        def read(endpoint, *, repository):
            assert repository == target.repository
            return (event if any(part in endpoint for part in ("publish.yml", "/101", "/201")) else producer).read(endpoint)

        def execute(command, **kwargs):
            return (event if "/201/zip" in command[-1] else producer).execute(command, **kwargs)

        def download(root, repo, identifier, limit):
            assert (root, repo) == (checkout, target.repository)
            (name,) = (name for name, item in inventory.items() if item["id"] == identifier)
            return payloads[name]

        resources.enter_context(substitute("research_repo_tools.release_assets._remote_commit", returns(target.commit)))
        observation = resources.enter_context(substitute("research_repo_tools.release_assets._release_by_id", Recorder(returns(release))))
        resources.enter_context(substitute("research_repo_tools.release_assets.lookup_release", returns(release)))
        resources.enter_context(substitute("research_repo_tools.release_assets._download", download))
        resources.enter_context(substitute("research_repo_tools.published_event.api", read))
        resources.enter_context(substitute("research_repo_tools.release_validation.subprocess.run", execute))
        resources.enter_context(substitute("research_repo_tools.release_publishing.check_release_source", returns(target.commit)))
        cmd = [
            "--root",
            str(owner),
            "release",
            "evidence",
            "published-candidate",
            "event.toml",
            "--checkout",
            str(checkout),
            "--target",
            "target.json",
            "--transfer",
            "transfer.json",
            "--proof",
            "proof.json",
            "--native-policy",
            "evidence.toml",
            "--reproduced-archive",
            crate,
            "--tools",
            "tools.json",
        ]
        policy_files = {path: path.read_bytes() for path in (owner / "event.toml", owner / "evidence.toml")}
        replaced = False

        def replace_policies_after_capture(path, *, limit):
            nonlocal replaced
            data = _read_candidate_input(path, limit=limit)
            if path == owner / "transfer.json" and not replaced:
                for policy_path in policy_files:
                    policy_path.write_bytes(b"schema = 99\n")
                replaced = True
            return data

        def restore_policy_files(*args, **kwargs):
            accepted = verify_candidate_release(*args, **kwargs)
            for policy_path, original in policy_files.items():
                assert policy_path.read_bytes() == b"schema = 99\n"
                policy_path.write_bytes(original)
            return accepted

        with (
            substitute("research_repo_tools.candidate_reuse.verify_candidate_release", restore_policy_files),
            substitute("research_repo_tools.release_interfaces._read_candidate_input", replace_policies_after_capture),
        ):
            assert main(cmd) == 0
        assert len(event.downloads) == 1

        def replace_reproduction(*args, **kwargs):
            accepted = verify_candidate_release(*args, **kwargs)
            (owner / crate).write_bytes(b"another packaging run")
            return accepted

        with substitute("research_repo_tools.candidate_reuse.verify_candidate_release", replace_reproduction):
            verify_published_candidate(
                config.load(owner / "pyproject.toml", root=checkout),
                load_published_event_policy(owner / "event.toml"),
                target,
                transfer,
                proof,
                native,
                reproduced_archive=owner / crate,
                reproduced_tools=tools,
            )
            assert (owner / crate).read_bytes() == b"another packaging run"
            (owner / crate).write_bytes(payloads[crate])
            with redirect_stderr(io.StringIO()) as error:
                assert main(cmd) == 1
                assert "reproduced Cargo archive changed during verification" in error.getvalue()
        (owner / crate).write_bytes(payloads[crate])
        assert self.log.read_bytes() == self.acquisition_log
        dispatch = owner / "dispatch.json"
        dispatch.write_bytes(deterministic_json({"inputs": {"tag": target.tag, "transfer": transfer.decode(), "proof": json.dumps(proof)}}))
        hosted = ["--root", str(checkout), "--config", str(owner / "pyproject.toml"), "release", "workflow", "check-dispatch", "--target-dir", str(owner)]
        env = {
            "GITHUB_REPOSITORY": target.repository,
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_EVENT_PATH": str(dispatch),
            "GITHUB_SHA": target.commit,
            "GITHUB_REF": f"refs/tags/{target.tag}",
        }
        # The mutable draft authenticates staged bytes against the original signed artifact.
        staged = json.loads(transfer)
        staged["target"]["expected_title"] = target.tag
        incoming = owner / "incoming"
        frozen_event = dispatch.read_bytes()

        def stage_event():
            payload = deterministic_json(staged)
            dispatch.write_bytes(
                deterministic_json({"inputs": {"tag": target.tag, "transfer": payload.decode(), "digest": hashlib.sha256(payload).hexdigest()}})
            )

        stage_event()
        staged_env = {
            **env,
            "GITHUB_RUN_ID": "101",
            "GITHUB_WORKFLOW_REF": f"{target.repository}/.github/workflows/release-benchmarks.yml@refs/tags/{target.tag}",
        }
        commands = hosted[: hosted.index("check-dispatch")]
        receive = [*commands, "receive-benchmark", "--directory", os.path.relpath(incoming, checkout), "--repository", target.repository]
        verify = [*commands, "check-benchmark", "--directory", os.path.relpath(incoming, checkout)]
        confirm = [*commands, "confirm-benchmark", "--repository", target.repository]
        caller = owner / "caller" / "working directory"
        caller.mkdir(parents=True)
        draft = replace(release, draft=True, immutable=False, title=target.tag)
        with (
            chdir(caller),
            temporary_mapping(os.environ, staged_env),
            attribute(observation, "action", returns(draft)),
            substitute("research_repo_tools.release_staging._download", download),
            substitute("research_repo_tools.staged_benchmark.api", read),
            substitute(
                "research_repo_tools.staged_benchmark._configuration", returns({"benchmark-asset": archive, "benchmark-workflow": "release-benchmarks.yml"})
            ),
            substitute("research_repo_tools.staged_benchmark._native_policy_bytes", returns(policy_files[owner / "evidence.toml"])),
            substitute("research_repo_tools.staged_benchmark._checkout", Recorder()) as observed_source,
        ):
            assert main(receive) == 0
            assert main(verify) == 0
            assert main(verify) == 0
            # Replacing a live asset with identical bytes changes only its provider identity.
            name, identifier, size, digest = draft.assets[0]
            replacement = replace(
                draft,
                assets=((name, identifier + 1000, size, digest), *draft.assets[1:]),
                asset_states=tuple((i + 1000 if i == identifier else i, state) for i, state in draft.asset_states),
            )
            with substitute("research_repo_tools.release_staging._download", raises(AssertionError("confirmation downloaded asset bytes"))):
                assert main(confirm) == 0
                with substitute("research_repo_tools.release_assets._release_by_id", returns(replacement)), redirect_stderr(io.StringIO()) as errors:
                    assert main(confirm) == 1
                    assert "differ from the reviewed inventory" in errors.getvalue()
            assert self.log.read_bytes() == self.acquisition_log
            assert observed_source.calls[-1].args == (checkout, native.package, version, target.commit)
            output = owner / "fetch-step-output"
            with (
                temporary_mapping(os.environ, {"GITHUB_RUN_ATTEMPT": "2", "GITHUB_OUTPUT": str(output)}),
                substitute("research_repo_tools.registry_dispatch._benchmark_recovery", Recorder()) as history,
            ):
                inputs = json.loads(dispatch.read_bytes())["inputs"]
                recovery_target = replace(target, expected_title=target.tag)
                for command in (receive, verify, confirm):
                    with subtests.test(command=command[len(commands)]):
                        output.write_bytes(b"")
                        history.calls.clear()
                        history.action = returns(({"run_attempt": 2}, ["verified prior failure"]))
                        assert main(command) == 0
                        assert history.calls == [expected_call(recovery_target, "release-benchmarks.yml", 101, inputs)]
                        history.calls.clear()
                        history.action = raises(ValueError("benchmark recovery differs from the retained authorization"))
                        with redirect_stderr(io.StringIO()) as error:
                            assert main(command) == 1
                        assert "benchmark recovery differs from the retained authorization" in error.getvalue()
                        assert history.calls == [expected_call(recovery_target, "release-benchmarks.yml", 101, inputs)]
                        assert output.read_bytes() == b""
                        history.action = raises(subprocess.TimeoutExpired("gh", 120))
                        assert main(command) == 1
                        assert output.read_bytes() == (b"" if command == verify else b"transient_read=true\n")
                history.calls.clear()
                history.action = returns(({"run_attempt": 2}, []))
                for command in (receive, verify, confirm):
                    with subtests.test(unapproved=command[len(commands)]), redirect_stderr(io.StringIO()) as error:
                        assert main(command) == 1
                        assert "recovery differs from the current benchmark dispatch attempt" in error.getvalue()
                history.calls.clear()
                with (
                    temporary_mapping(os.environ, {"GITHUB_WORKFLOW_REF": f"{target.repository}/.github/workflows/release-benchmarks.yml@refs/heads/main"}),
                    redirect_stderr(io.StringIO()) as error,
                ):
                    assert main(confirm) == 1
                    assert "expected the original benchmark dispatch attempt" in error.getvalue()
                dispatch.write_bytes(deterministic_json({"inputs": {**inputs, "digest": "f" * 64}}))
                with redirect_stderr(io.StringIO()) as error:
                    assert main(confirm) == 1
                    assert "staged batch differs from the trusted transfer" in error.getvalue()
                stage_event()
                assert not history.calls
            output.write_bytes(b"")
            with temporary_mapping(os.environ, {"GITHUB_OUTPUT": str(output)}):
                with substitute("research_repo_tools.release_assets._release_by_id", returns(replacement)):
                    assert main(confirm) == 1
                    assert output.read_bytes() == b""
                with substitute("research_repo_tools.release_assets._release_by_id", raises(subprocess.TimeoutExpired("gh", 600))):
                    assert main(confirm) == 1
                    assert output.read_bytes() == b"transient_read=true\n"
                output.write_bytes(b"")
                with substitute("research_repo_tools.release_staging._download", raises(ValueError("changed content"))):
                    assert main(receive) == 1
                    assert output.read_bytes() == b""
                with substitute("research_repo_tools.release_staging._download", raises(subprocess.TimeoutExpired("gh", 600))):
                    assert main(receive) == 1
                    assert output.read_bytes() == b"transient_read=true\n"
            malformed_dispatch = json.loads(dispatch.read_bytes())
            malformed_dispatch["inputs"]["transfer"] = staged
            dispatch.write_bytes(deterministic_json(malformed_dispatch))
            with redirect_stderr(io.StringIO()) as error:
                assert main(receive) == 1
                assert "expected the serialized original benchmark transfer" in error.getvalue()
            stage_event()
            with temporary_mapping(os.environ, {"GITHUB_WORKFLOW_REF": f"{target.repository}/.github/workflows/other.yml@refs/tags/{target.tag}"}):
                with redirect_stderr(io.StringIO()) as error:
                    assert main(verify) == 1
                    assert "requires the configured workflow" in error.getvalue()
            extra = incoming / "unexpected.txt"
            extra.write_bytes(b"unreviewed")
            with redirect_stderr(io.StringIO()) as error:
                assert main(verify) == 1
                assert "requires the complete staged crate, archive, policy and acceptance" in error.getvalue()
            extra.unlink()
            for key, value in (("GITHUB_SHA", "0" * 40), ("GITHUB_REF", "refs/tags/v9.0.0")):
                with subtests.test(changed=key), temporary_mapping(os.environ, {key: value}):
                    assert main(receive) == 1
                    assert main(verify) == 1
            staged["assets"][crate]["id"] += 500
            stage_event()
            assert main(receive) == 1
            staged["assets"][crate]["id"] -= 500
            stage_event()
            (incoming / crate).write_bytes(b"changed")
            assert main(verify) == 1
            renewed = json.loads(accepted)
            renewed["native"]["artifact"]["id"] += 1
            for name, data in ((crate, b"changed"), ("acceptance.json", deterministic_json(renewed))):
                original = json.loads(deterministic_json(staged))
                assert data != payloads[name]
                (incoming / name).write_bytes(data)
                item = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                staged["inputs"][name] = item
                staged["assets"][name].update(item)
                stage_event()
                assert main(verify) == 1
                (incoming / name).write_bytes(payloads[name])
                staged = original
        dispatch.write_bytes(frozen_event)
        with (
            temporary_mapping(os.environ, env),
            substitute("research_repo_tools.registry_dispatch._policy", returns(load_published_event_policy(owner / "event.toml"))),
            substitute("research_repo_tools.release_workflow._released_workflow_policy", returns(None)),
            substitute("research_repo_tools.registry_dispatch._compare_crate", returns(owner / crate)),
            substitute("research_repo_tools.registry_dispatch._tools", returns(tools)),
            substitute("research_repo_tools.release_interfaces.load_evidence_policy", returns(native)),
        ):
            for race, diagnostic in (("rerun", "published event run differs"), ("prerelease", "stable"), ("unchanged", None)):
                event.run["run_attempt"] = 1
                observation.action = returns(release)

                def registry_lookup(registry, package, version):
                    if race == "rerun":
                        event.run["run_attempt"] = 2
                    elif race == "prerelease":
                        observation.action = returns(replace(release, prerelease=True))
                    return RegistryVersion(package=package, version=version, status=AbsentVersion(registry))

                with subtests.test(race=race), substitute("research_repo_tools.registry_dispatch.lookup_version", Recorder(registry_lookup)) as lookup:
                    with redirect_stderr(io.StringIO()) as error:
                        assert main(hosted) == int(diagnostic is not None), error.getvalue()
                        if diagnostic:
                            assert diagnostic in error.getvalue()
                    assert len(lookup.calls) == 1
        # A failed release event has no receipt ZIP. Recover from the release-specific
        # title in the original provider run and verify the same reviewed candidate.
        from research_repo_tools import registry_dispatch

        validator = "Verify published release"
        retain = "Retain published release receipt"
        recovery_policy = load_published_event_policy(owner / "event.toml")
        recovery_policy = replace(recovery_policy, validation=replace(recovery_policy.validation, required_steps=(("published-release", (validator, retain)),)))
        settings = config.load(owner / "pyproject.toml", root=checkout)
        (owner / "reviewed.sha256").write_bytes(proof["transfer"].encode("ascii"))
        (owner / "evidence").mkdir()
        accepted_native = deterministic_json(json.loads(accepted)["native"])
        native_record = owner / "evidence/selection.json"
        native_record.write_bytes(accepted_native)
        (owner / "acquisition.sha256").write_bytes(proof["acquisition"].encode("ascii"))
        (owner / "publication.sha256").write_bytes(proof["publication"].encode("ascii"))
        failed = dict(event.run, run_attempt=1, conclusion="failure")
        rerun = dict(failed, run_attempt=2, conclusion="failure")

        def recovery_read(endpoint, *, repository):
            if endpoint == "actions/runs/101":
                return dict(rerun)
            if endpoint == "actions/runs/101/attempts/1":
                return dict(failed)
            if endpoint.startswith("actions/workflows/7/runs?event=release"):
                return {"total_count": 1, "workflow_runs": [dict(rerun)]}
            return read(endpoint, repository=repository)

        failed_job: dict[str, Any] = dict(
            event.jobs[0],
            conclusion="failure",
            steps=[
                {"name": "Install pinned tooling", "status": "completed", "conclusion": "failure"},
                {"name": validator, "status": "completed", "conclusion": "skipped"},
                {"name": retain, "status": "completed", "conclusion": "skipped"},
            ],
        )
        receipt_path = owner / "recovered-event.json"
        with (
            attribute(event, "artifacts", []),
            attribute(event, "jobs", [failed_job]),
            attribute(
                event,
                "workflow_text",
                b"on: {release: {types: [published]}}\nrun-name: Verify published release ${{ github.event.release.tag_name }} (release ${{ github.event.release.id }})\n",
            ),
            substitute("research_repo_tools.registry_dispatch._policy", returns(recovery_policy)),
            substitute("research_repo_tools.registry_dispatch.acquisition_directory", returns(owner)),
            substitute("research_repo_tools.registry_dispatch._compare_crate", returns(owner / crate)),
            substitute("research_repo_tools.registry_dispatch._tools", returns(tools)),
            substitute("research_repo_tools.registry_dispatch.api", recovery_read),
            substitute("research_repo_tools.published_event.api", recovery_read),
            substitute("research_repo_tools.release_interfaces.load_evidence_policy", returns(native)),
            substitute("research_repo_tools.release_workflow._released_workflow_policy", returns(None)),
            temporary_mapping(os.environ, env),
        ):
            observation.action = returns(release)

            def recover():
                registry_dispatch.recover_event(settings, target, owner, run=101, target_dir=owner)

            with temporary_mapping(failed_job, {"conclusion": "success"}), pytest.raises(ValueError, match="expected completed/failure"):
                recover()
            assert not receipt_path.exists()
            for change in (
                {"display_title": "Verify published release v9.0.0 (release 101)"},
                {"id": 102},
                {"event": "workflow_dispatch"},
                {"head_sha": "f" * 40},
            ):
                with temporary_mapping(failed, change), pytest.raises(ValueError, match="published event run differs"):
                    recover()
                assert not receipt_path.exists()
            with temporary_mapping(failed_job["steps"][1], {"conclusion": "failure"}), pytest.raises(ValueError, match="required step"):
                recover()
            with temporary_mapping(failed_job["steps"][0], {"conclusion": "success"}), pytest.raises(ValueError, match="missing failed setup"):
                recover()
            with attribute(event, "artifacts", [event.artifact]), pytest.raises(ValueError, match="original receipt artifact conflicts"):
                recover()
            with attribute(event, "workflow_text", b"on: {release: {types: [published]}}\n"), pytest.raises(ValueError, match="run-name bound"):
                recover()
            assert not receipt_path.exists()
            native_record.write_bytes(b"{}")
            with pytest.raises(ValueError, match="native selection differs"):
                recover()
            native_record.write_bytes(accepted_native)
            check_candidate = registry_dispatch._check_candidate

            def reject_change_during_recheck(path, replacement, diagnostic):
                original = path.read_bytes() if path.exists() else None

                def candidate_with_changing_handoff(*args, **kwargs):
                    digest, verify_provider = check_candidate(*args, **kwargs)

                    def recheck():
                        verify_provider()
                        path.write_bytes(replacement)

                    return digest, recheck

                with (
                    attribute(registry_dispatch, "_check_candidate", candidate_with_changing_handoff),
                    pytest.raises(ValueError, match=diagnostic),
                ):
                    recover()
                assert not receipt_path.exists()
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)

            reject_change_during_recheck(native_record, b"{}", "native selection differs")
            reject_change_during_recheck(owner / "transfer.json", b"{}", "staging transfer changed")
            reject_change_during_recheck(owner / crate, b"other crate", "reviewed evidence changed")
            reject_change_during_recheck(owner / "published-event.json", b"{}", "conflicts with the original published-event selection")
            retention_steps = [dict(step, conclusion=result) for step, result in zip(failed_job["steps"], ("success", "success", "failure"), strict=True)]
            with attribute(event, "jobs", [failed_job, failed_job]), pytest.raises(ValueError, match="ambiguous original published verification steps"):
                recover()
            assert not receipt_path.exists()
            for steps, diagnostic in (
                ([retention_steps[0], retention_steps[2], retention_steps[1]], "retention must follow"),
                ([*retention_steps, dict(name="Other check", status="completed", conclusion="failure")], "only failed step"),
            ):
                with subtests.test(diagnostic=diagnostic), temporary_mapping(failed_job, {"steps": steps}), pytest.raises(ValueError, match=diagnostic):
                    recover()
                assert not receipt_path.exists()
            with temporary_mapping(failed_job, {"steps": retention_steps}):
                for artifacts in ([], [event.artifact]):
                    with subtests.test(stored=bool(artifacts)), attribute(event, "artifacts", artifacts):
                        recover()
                        retained = receipt_path.read_bytes()
                        recover()
                        assert receipt_path.read_bytes() == retained
                        dispatch.write_bytes(deterministic_json({"inputs": {"tag": target.tag, "transfer": transfer.decode(), "proof": retained.decode()}}))
                        with substitute(
                            "research_repo_tools.registry_dispatch.lookup_version",
                            returns(RegistryVersion(package=native.package, version=version, status=AbsentVersion("crates-io"))),
                        ):
                            assert main(hosted) == 0
                        with attribute(event, "artifacts", [event.artifact, event.artifact]), pytest.raises(ValueError, match="conflicts"):
                            recover()
                        assert receipt_path.read_bytes() == retained
                        receipt_path.unlink()
                with attribute(event, "artifacts", [{**event.artifact, "expired": True}]), pytest.raises(ValueError):
                    recover()
                assert not receipt_path.exists()
                changed = {**event.artifact, "digest": "sha256:" + "f" * 64}
                with attribute(event, "artifacts", [changed]), pytest.raises(ValueError, match="original receipt changed"):
                    recover()
                assert not receipt_path.exists()
            recover()
            frozen = receipt_path.read_bytes()
            (owner / "draft").mkdir()
            (owner / "draft/target.json").write_bytes(serialize_release_target(target))
            (checkout / "Cargo.toml").write_bytes(f'[package]\nname="{native.package}"\nversion="{version}"\n'.encode())
            with (
                substitute("research_repo_tools.release_workflow._state", returns(owner)),
                substitute("research_repo_tools.release_workflow._release_head", returns(target.commit)),
                substitute("research_repo_tools.release_workflow.require_release_checkout", returns(None)),
            ):
                assert (
                    main(
                        [
                            "--config",
                            str(owner / "pyproject.toml"),
                            "--root",
                            str(checkout),
                            "release",
                            "workflow",
                            "recover-event",
                            target.tag,
                            "--run-id",
                            "101",
                            "--target-dir",
                            str(owner),
                        ]
                    )
                    == 0
                )
            assert receipt_path.read_bytes() == frozen
            recovered = json.loads(frozen)
            assert (recovered["run"], recovered["attempt"]) == (101, 1)
            assert "artifact" not in recovered
            dispatch.unlink()
            with (
                substitute(
                    "research_repo_tools.registry_dispatch.lookup_version",
                    returns(RegistryVersion(package=native.package, version=version, status=AbsentVersion("crates-io"))),
                ),
                substitute("research_repo_tools.registry_dispatch._history", Recorder(returns([]))) as history,
                substitute(
                    "research_repo_tools.registry_dispatch.run_command_bytes", Recorder(returns(subprocess.CompletedProcess([], 0, b'{"workflow_run_id":333}')))
                ) as send,
            ):
                registry_dispatch.upload(settings, target, owner)
                inputs = json.loads(dispatch.read_bytes())["inputs"]
                assert inputs["proof"].encode() == frozen
                assert inputs["transfer"].encode() == transfer
                history.action = returns([dict(id=333, run_attempt=1, status="in_progress", conclusion=None)])
                with redirect_stdout(io.StringIO()) as out:
                    registry_dispatch.upload(settings, target, owner)
                assert "Continue the existing registry deployment" in out.getvalue()
                with temporary_mapping(failed_job, {"id": 999}), pytest.raises(ValueError, match="differs from the original provider records"):
                    registry_dispatch.upload(settings, target, owner)
                assert len(send.calls) == 1
            for supplied, expected in (
                (recovered, None),
                ({**recovered, "artifact": 201}, "registry dispatch proof fields"),
                ({**recovered, "attempt": 2}, "conflicting original published event selection"),
                ({**recovered, "acquisition": "0" * 64}, "Step 1"),
                ({**recovered, "recovery": "9" * 64}, "provider records"),
            ):
                dispatch.write_bytes(deterministic_json({"inputs": {"tag": target.tag, "transfer": transfer.decode(), "proof": json.dumps(supplied)}}))
                with (
                    substitute(
                        "research_repo_tools.registry_dispatch.lookup_version",
                        returns(RegistryVersion(package=native.package, version=version, status=AbsentVersion("crates-io"))),
                    ),
                    redirect_stderr(io.StringIO()) as error,
                ):
                    assert main(hosted) == int(expected is not None), error.getvalue()
                    if expected:
                        assert expected in error.getvalue()
            dispatch.write_bytes(deterministic_json({"inputs": {"tag": target.tag, "transfer": transfer.decode(), "proof": frozen.decode()}}))

            def change_attempt(registry, package, version):
                rerun["run_attempt"] = 3
                return RegistryVersion(package=package, version=version, status=AbsentVersion(registry))

            with (
                substitute("research_repo_tools.registry_dispatch.lookup_version", change_attempt),
                redirect_stderr(io.StringIO()) as error,
            ):
                assert main(hosted) == 1
                assert "changed during recovery" in error.getvalue()
            observation.action = returns(replace(release, assets=assets[:-1]))
            with pytest.raises(ValueError, match="reviewed inventory"):
                recover()
            assert receipt_path.read_bytes() == frozen
        observation.action = returns(release)
        for filename, bad, diagnostic in (
            ("proof.json", deterministic_json({**proof, "acquisition": "9" * 64}), "assertions differ from trusted Step 1 handoff"),
            ("proof.json", deterministic_json({**proof, "publication": "9" * 64}), "publication"),
            ("proof.json", deterministic_json({**proof, "acceptance": "9" * 64}), "acceptance"),
            ("tools.json", deterministic_json({**tools, "rustc": "another compiler"}), "Cargo reproduction bytes or tools differ"),
            (crate, b"changed reproduction", "Cargo archive is not a readable"),
        ):
            original = (owner / filename).read_bytes()
            with subtests.test(filename=filename, diagnostic=diagnostic), redirect_stderr(io.StringIO()) as error:
                (owner / filename).write_bytes(bad)
                assert main(cmd) == 1
                assert diagnostic in error.getvalue()
                (owner / filename).write_bytes(original)
        assert self.log.read_bytes() == self.acquisition_log

    def test_candidate_forwards_cargo_reproduction_and_preserves_native_rejection(self, candidate, cargo_policy):
        provider = candidate.provider
        accepted = candidate.accepted
        archive = self.root / "reproduced.crate"
        tools = {"cargo": "fixture-cargo", "rustc": "fixture-rustc"}
        reproduce = partial(candidate.verify, native_policy=cargo_policy, reproduced_archive=archive, reproduced_tools=tools)
        assert reproduce(expected=accepted) == accepted
        assert provider.calls[-1].args[0] == cargo_policy
        assert provider.calls[-1].kwargs["expected"] == deterministic_json(json.loads(accepted)["native"])
        assert provider.calls[-1].kwargs["reproduced_archive"] == archive
        assert provider.calls[-1].kwargs["reproduced_tools"] == tools
        provider.action = raises(ValueError("Cargo reproduction bytes or tools differ from retained validation"))
        with pytest.raises(ValueError, match="Cargo reproduction"):
            reproduce()

    def test_candidate_binding_reuses_one_acquisition_after_final_merge(self, candidate):
        policy = candidate.policy
        accepted = candidate.accepted
        assert serialize_candidate_policy(parse_candidate_policy(serialize_candidate_policy(policy))) == serialize_candidate_policy(policy)
        receipt = json.loads(accepted)
        assert receipt["binding"]["changed"] == ["README.md"]
        assert receipt["binding"]["candidate"]["revision"] == "b" * 40
        assert receipt["binding"]["candidate"]["dirty"]
        assert receipt["binding"]["final"]["revision"] == "c" * 40
        original = write_run(self.root, candidate.evidence)
        (self.root / "policy.json").write_bytes(serialize_candidate_policy(policy))
        (self.root / "accepted.json").write_bytes(accepted)
        assert candidate.verify(expected=accepted) == accepted
        assert candidate.provider.calls[-1].kwargs["expected"] == deterministic_json(receipt["native"])
        for _ in range(2):
            publish_publication(plan_candidate_archive(self.root, "run.json", "evidence.json", "policy.json", "accepted.json", "release.tar.gz"))
            retained = verify_candidate_archive(
                self.root / "release.tar.gz", policy, accepted, target=ReleaseTarget("example/library", PAIR.current, 7, "c" * 40)
            )
            assert serialize_evidence(retained) == original
        (self.root / "release.tar.gz").write_bytes(b"replaced before approval")
        with pytest.raises(ValueError, match="artifact bytes changed"):
            verify_candidate_archive(self.root / "release.tar.gz", policy, accepted)
        assert self.log.read_bytes() == self.acquisition_log

    def test_candidate_cli_freezes_and_revalidates_step_two_without_acquisition(self, candidate):
        policy = candidate.policy
        write_run(self.root, candidate.evidence)
        (self.root / "policy.json").write_bytes(serialize_candidate_policy(policy))
        args = self.write_candidate_command(policy)
        with (
            tempfile.TemporaryDirectory(prefix="candidate caller ") as caller,
            chdir(caller),
            substitute("research_repo_tools.release_interfaces.require_release_checkout", returns(None)),
        ):
            assert main([*args, "--output", "step-two.json"]) == 0
            assert (self.root / "step-two.json").read_bytes() == candidate.accepted
            assert main([*args, "--acceptance", "step-two.json", "--output", "approval.json"]) == 0
            assert (self.root / "approval.json").read_bytes() == candidate.accepted
            # Explicit Python identity must also reach the candidate command,
            # even while the benchmark source retains its Cargo package.
            (self.root / "pyproject.toml").write_text(
                f'[project]\nname="python-fixture"\nversion="{policy.tag.removeprefix("v")}"\n', encoding="utf-8", newline="\n"
            )
            configuration = self.root / "native.toml"
            configuration.write_bytes(b'package-kind="python"\n' + configuration.read_bytes().replace(b'package="fixture"', b'package="python-fixture"'))
            assert main([*args, "--output", "python-step-two.json"]) == 0
            assert candidate.provider.calls[-1].args[0].package_kind == "python"
            assert candidate.provider.calls[-1].args[0].package == "python-fixture"
            assert list(Path(caller).iterdir()) == []
        assert self.log.read_bytes() == self.acquisition_log

    def test_candidate_binding_rejects_final_inputs_and_stale_independent_assertions(self, candidate, subtests):
        policy = candidate.policy
        raw_policy = json.loads(serialize_candidate_policy(policy))
        raw_policy["candidate"]["source_sha256"] = "f" * 64
        with pytest.raises(ValueError, match="differs from its export receipt"):
            parse_candidate_policy(deterministic_json(raw_policy))
        with pytest.raises(ValueError, match="differs from its export receipt"):
            replace(policy, candidate=replace(policy.candidate, source_sha256=None))
        for name, data in (
            ("revision", b"changed"),
            ("bench.py", b"changed"),
            ("Cargo.toml", b"changed"),
            ("Cargo.toml", (self.root / "Cargo.toml").read_bytes() + b"\n# changed\n"),
            ("input-shared.json", b"changed"),
            ("new-build-input", b"added"),
            ("input-shared.json", None),
        ):
            diagnostic = "release dependency provenance: Expected '='" if name == "Cargo.toml" and data == b"changed" else "undeclared final-tree"
            with subtests.test(name=name, data=data), self.changed_tree({name: data}), pytest.raises(ValueError, match=diagnostic):
                candidate.verify()
        raw_policy = json.loads(serialize_candidate_policy(policy))
        removed = raw_policy["observations"].pop()
        assert removed["phase"] == "current"
        assert any(row["phase"] == "current" for row in raw_policy["observations"])
        with pytest.raises(ValueError, match="every available suite in every trial"):
            parse_candidate_policy(deterministic_json(raw_policy))
        assert policy.observations[0][2] == "baseline"
        for changed in (
            replace(policy, identity="0" * 64),
            replace(policy, commit="d" * 40),
            replace(policy, observations=policy.observations[1:]),
            replace(policy, measurement=replace(policy.measurement, outputs=())),
            replace(policy, acquisition_owner="github-actions"),
        ):
            with subtests.test(changed=changed), pytest.raises(ValueError):
                candidate.verify(policy=changed, expected=candidate.accepted)
        candidate.provider.action = returns(deterministic_json({"artifact": {"id": 124}, "commit": "c" * 40}))
        with pytest.raises(ValueError, match="approved"):
            candidate.verify(expected=candidate.accepted)
        with pytest.raises(ValueError, match="report/document"):
            replace(policy.measurement, outputs=("bench.py",))
        for name in ("Cargo.toml", "settings.json", "build.py", "CMakeLists.txt"):
            with subtests.test(name=name), pytest.raises(ValueError):
                replace(policy.measurement, outputs=(name,))
        suite = policy.measurement.suites[0]
        with pytest.raises(ValueError, match="overlaps"):
            replace(
                policy.measurement,
                suites=(
                    replace(
                        suite,
                        measurement=replace(
                            suite.measurement, measurement=replace(suite.measurement.measurement, harness=(*suite.measurement.harness, "readme.md"))
                        ),
                    ),
                ),
                outputs=("README.md",),
            )
        # A candidate cannot substitute its own freshly computed acceptance
        # assertions for the Step 1 pin retained by the acquisition owner.
        self_derived = replace(policy, acquisition_owner="github-actions")
        with pytest.raises(ValueError, match="trusted Step 1"):
            candidate.verify(policy=self_derived)


class TestProgress:
    def test_long_finite_cadence_keeps_stage_events(self) -> None:
        events = []
        waiting = Event()

        class ObservedStop(Event):
            @override
            def wait(self, timeout=None):
                waiting.set()
                if timeout is not None and timeout > TIMEOUT_MAX:
                    raise OverflowError("heartbeat timeout exceeds the native wait limit")
                return super().wait(timeout)

        reporter = ProgressReporter(mode="none", cadence=sys.float_info.max, observer=events.append)
        with substitute("research_repo_tools.performance_progress.Event", ObservedStop), reporter.stage("preparation"):
            assert waiting.wait(5)
        assert [event["event"] for event in events] == ["started", "finished"]

    def test_invalid_inventory_or_duration_preserves_the_previous_budget(self, subtests):
        events = []
        reporter = ProgressReporter(mode="none", observer=events.append)
        reporter.budget({"build": 2})
        reporter.accept("build", 1, 0)
        invalid_budgets = (({1: 1}, None, None), ({"build": 1}, {"xy": 1}, None), ({"build": 1}, None, False))
        for counts, inventory, duration in invalid_budgets:
            with subtests.test(counts=counts, inventory=inventory, duration=duration), pytest.raises(ValueError):
                reporter.budget(cast(Any, counts), duration, inventory=cast(Any, inventory))
        with pytest.raises(ValueError):
            reporter.accept("build", 1, True)
        assert (reporter.total, reporter.completed, len(events)) == (2, 1, 2)
        reporter.accept("build", 1, 0)
        assert events[-1]["remaining"] == 0

    def test_observer_owns_its_event_without_changing_streamed_json(self) -> None:
        observed = []

        def consume(event: dict[str, object]) -> None:
            observed.append(event.copy())
            event.clear()

        stream = io.StringIO()
        reporter = ProgressReporter(mode="json", stream=stream, observer=consume)
        reporter.budget({"build": 1}, inventory={("core", "current"): 1})
        event = json.loads(stream.getvalue())
        assert observed == [event]
        assert event["event"] == "budget"
        assert event["inventory"] == [{"suite": "core", "phase": "current", "total": 1, "completed": 0, "remaining": 1}]

    def test_failed_output_name_validation_scales_with_file_count(self):
        work = []
        normalize = unicodedata.normalize
        with tempfile.TemporaryDirectory() as temporary:
            for count in (64, 128):
                root = Path(temporary).resolve() / str(count)
                root.mkdir()
                for index in range(count):
                    (root / f"{index:03}.bin").write_bytes(b"\x00\xff\r\n")
                with substitute("unicodedata.normalize", Recorder(normalize)) as observed:
                    result = capture_failed_output(root)
                assert result["status"] == "retained"
                assert len(result["files"]) == count
                work.append(len(observed.calls))
        assert work[0] > 0
        assert work[1] <= 3 * work[0], "doubling files must not revalidate every previous name"

    def test_failed_output_distinguishes_missing_and_inaccessible_directory(self, tmp_path, monkeypatch):
        directory = tmp_path / "out"
        assert capture_failed_output(directory)["status"] == "absent"
        directory.mkdir()
        (directory / "trial").write_bytes(b"sample")
        deny_stat_once(monkeypatch, directory)
        result = capture_failed_output(directory)
        assert result["status"] == "unavailable" and result["files"] == {}
        assert "PermissionError" in result["reason"]
        assert capture_failed_output(directory)["status"] == "retained"

    def test_failed_output_retains_prefix_on_portable_aliases_or_read_failure(self, subtests):
        for first, later in (("A.bin", "a.bin"), ("e\u0301.bin", "\u00e9.bin"), ("Data/a.bin", "data/b.bin")):
            with subtests.test(first=first, later=later), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                path = root / first
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"\x00\xff\r\n")
                # Model the stored names directly: native filesystems may
                # normalize Unicode or refuse distinct case aliases.
                entries = [(path.parent, [], [path.name]), ((root / later).parent, [], [(root / later).name])]
                with attribute(Path, "walk", returns(iter(entries))):
                    result = capture_failed_output(root)
                assert result["status"] == "unavailable"
                assert result["files"] == {first: base64.b64encode(b"\x00\xff\r\n").decode("ascii")}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "a.bin").write_bytes(b"\x00\xff\r\n")
            later = root / "z.bin"
            later.write_bytes(b"unreadable")
            original_open = Path.open

            def fail_open(path, *args, **kwargs):
                if path == later:
                    raise OSError("modeled read failure")
                return original_open(path, *args, **kwargs)

            with attribute(Path, "open", fail_open):
                result = capture_failed_output(root)
            assert result["status"] == "unavailable"
            assert result["files"] == {"a.bin": base64.b64encode(b"\x00\xff\r\n").decode("ascii")}

    def test_preparation_failure_survives_failed_terminal_reporting(self) -> None:
        reporting = OSError("progress stream failed")

        def observer(event):
            if event["event"] == "failed":
                raise reporting

        reporter = ProgressReporter(mode="none", observer=observer)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            with pytest.raises(ExceptionGroup) as caught:
                measure_pair(root, plan(root / "calls.log"), PAIR, resume=True, progress=reporter)
            original, secondary = caught.value.exceptions
            assert isinstance(original, ValueError)
            assert "resume requires an explicit checkpoint" in str(original)
            assert secondary is reporting
            assert list(root.iterdir()) == []

    def test_failed_progress_reporting_preserves_failure_and_interruption(self, subtests) -> None:
        for original in (ValueError("acquisition failed"), KeyboardInterrupt("acquisition interrupted")):
            reporting = OSError("progress stream failed")

            def observer(event):
                if event["event"] in {"failed", "interrupted"}:
                    raise reporting

            reporter = ProgressReporter(mode="none", observer=observer)
            with subtests.test(original=original), pytest.raises(BaseExceptionGroup) as caught:
                with reporter.stage("acquisition"):
                    raise original
            assert caught.value.exceptions == (original, reporting)

    def test_interrupt_during_heartbeat_startup_stops_worker(self) -> None:
        start = Thread.start
        stopped = Event()
        workers = []
        events = []
        reporter = ProgressReporter(mode="none", observer=events.append)

        def interrupt(worker):
            workers.append(worker)
            start(worker)
            raise KeyboardInterrupt

        try:
            with substitute("research_repo_tools.performance_progress.Event", returns(stopped)), attribute(Thread, "start", interrupt):
                with pytest.raises(KeyboardInterrupt), reporter.stage("acquisition"):
                    pytest.fail("acquisition started after interruption")
            assert not workers[0].is_alive()
            assert [item["event"] for item in events] == ["started", "interrupted"]
        finally:
            stopped.set()
            for worker in workers:
                worker.join()

    def test_heartbeat_errors_reach_the_caller_after_the_worker_stops(self, subtests) -> None:
        for original in (None, ValueError("native command failed"), KeyboardInterrupt("native command interrupted")):
            observed = Event()
            events = []
            reporting = OSError("heartbeat observer failed")

            def observer(event):
                events.append(event["event"])
                if event["event"] == "heartbeat":
                    observed.set()
                    raise reporting

            reporter = ProgressReporter(mode="none", cadence=1, observer=observer)
            with (
                subtests.test(original=original),
                substitute("threading.excepthook", Recorder()) as uncaught,
                pytest.raises(OSError if original is None else BaseExceptionGroup) as caught,
            ):
                with reporter.stage("acquisition"):
                    assert observed.wait(10), "heartbeat did not run"
                    if original is not None:
                        raise original
            if original is None:
                assert caught.value is reporting
            else:
                assert isinstance(caught.value, BaseExceptionGroup)
                assert caught.value.exceptions == (original, reporting)
            assert not uncaught.calls
            assert events[-1] == ("interrupted" if isinstance(original, KeyboardInterrupt) else "failed")
            assert "finished" not in events

    def test_checkpoint_cleanup_preserves_errors_and_retained_recovery_state(self, subtests) -> None:
        for original in (None, ValueError("acquisition failed"), KeyboardInterrupt("interrupted")):
            with subtests.test(original=original), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve() / "checkpoint"
                lock = root / ".writer"
                rmdir = Path.rmdir
                cleanup_error = OSError("lock removal failed")
                journal = None

                def fail_cleanup(path):
                    if path == lock:
                        raise cleanup_error
                    return rmdir(path)

                with (
                    attribute(Path, "rmdir", fail_cleanup),
                    pytest.raises(OSError if original is None else BaseExceptionGroup) as caught,
                ):
                    with open_checkpoint(root, {"fixture": "one"}, ("shared",), resume=False) as journal:
                        journal.accept("shared", {"complete": True})
                        if original is not None:
                            raise original
                if original is not None:
                    assert isinstance(caught.value, BaseExceptionGroup)
                    assert caught.value.exceptions[0] is original
                    recovery = caught.value.exceptions[1]
                else:
                    recovery = caught.value
                assert recovery is cleanup_error
                assert str(lock) in " ".join(cleanup_error.__notes__)
                assert str(lock) in format_exception_diagnostics(caught.value)
                assert lock.is_dir()
                assert journal is not None
                with pytest.raises(ValueError, match="closed"):
                    journal.read()
                with pytest.raises(ValueError, match="unresolved writer"), open_checkpoint(root, {"fixture": "one"}, ("shared",), resume=True):
                    pytest.fail("cleanup failure silently released ownership")
                lock.rmdir()  # Explicit owner recovery retains the completed unit.
                with open_checkpoint(root, {"fixture": "one"}, ("shared",), resume=True) as resumed:
                    assert resumed.read() == {"shared": {"complete": True}}

    def test_default_heartbeat_waits_five_minutes_and_stage_events_are_immediate(self) -> None:
        now = [0.0]
        events = []
        reporter = ProgressReporter(mode="none", observer=events.append, clock=lambda: now[0])
        reporter.budget({"shared": 1})
        now[0] = 299
        reporter.emit("heartbeat")
        assert [event["event"] for event in events] == ["budget"]
        now[0] = 300
        reporter.emit("heartbeat")
        assert [event["event"] for event in events] == ["budget", "heartbeat"]
        with reporter.stage("acquisition", phase="current"):
            assert events[-1]["event"] == "started"
        assert events[-1]["event"] == "finished"
        assert events[-1]["elapsed_seconds"] == 300

    def test_cli_heartbeat_defaults_and_shorter_or_longer_overrides(self, subtests) -> None:
        for command in ("measure", "release"):
            outputs = ["--payload", "run.json", "--manifest", "evidence.json"] if command == "measure" else []
            for arguments, expected in (([], 300), (["--progress-cadence", "60"], 60), (["--progress-cadence", "600"], 600)):
                with subtests.test(command=command, arguments=arguments):
                    options = parser().parse_args(["performance", command, "measurement.toml", *outputs, *arguments])
                    reporter = ProgressReporter(mode="none", cadence=options.progress_cadence)
                    assert reporter.cadence == expected

    def test_checkpoint_handle_expires_with_its_exclusive_owner(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve() / "checkpoint"
            with open_checkpoint(root, {"fixture": "one"}, ("shared",), resume=False) as expired:
                assert expired.read() == {}
            with open_checkpoint(root, {"fixture": "one"}, ("shared",), resume=True) as current:
                with pytest.raises(ValueError, match="closed"):
                    expired.accept("shared", {"fixture": "expired"})
                with pytest.raises(ValueError, match="closed"):
                    expired.read()
                assert current.read() == {}
                current.accept("shared", {"fixture": "current"})
                assert current.read() == {"shared": {"fixture": "current"}}

    def test_unknown_zero_count_work_is_rejected_without_mutation(self) -> None:
        events = []
        reporter = ProgressReporter(mode="none", observer=events.append)
        reporter.suite, reporter.phase = "suite", "current"
        reporter.budget({"known": 1}, inventory={("suite", "current"): 1})
        with pytest.raises(ValueError, match="inventory"):
            reporter.accept("unknown", 0, 0)
        reporter.emit("snapshot", force=True)
        assert events[-1]["completed"] == 0
        assert events[-1]["remaining"] == 1
        reporter.accept("known", 1, 1)
        assert events[-1]["remaining"] == 0

    def test_fake_clock_counts_unknown_eta_cadence_and_json_contract(self) -> None:
        now = [0.0]
        output = io.StringIO()
        reporter = ProgressReporter(mode="json", stream=output, clock=lambda: now[0], cadence=5)
        reporter.budget({"shared": 4, "unseen": 2}, 30)
        for _ in range(100):
            reporter.emit("heartbeat")
        assert len(output.getvalue().splitlines()) == 1
        reporter.accept("shared", 2, 10)
        event = json.loads(output.getvalue().splitlines()[-1])
        assert event["completed"] == 2
        assert event["eta_seconds"] is None
        reporter.accept("unseen", 2, 20)
        assert json.loads(output.getvalue().splitlines()[-1])["eta_seconds"] == 10
        now[0] = 6
        reporter.emit("heartbeat")
        assert json.loads(output.getvalue().splitlines()[-1])["elapsed_seconds"] == 6
        with pytest.raises(ValueError, match="exceeds"):
            reporter.accept("shared", 3, 1)
        with pytest.raises(KeyboardInterrupt), reporter.stage("acquisition", suite="shared", phase="current"):
            raise KeyboardInterrupt()
        last = json.loads(output.getvalue().splitlines()[-1])
        assert (last["event"], last["state"], last["remaining"]) == ("interrupted", "acquisition", 2)

    def test_unrepresentable_eta_keeps_validated_work_and_emits_json(self) -> None:
        output = io.StringIO()
        reporter = ProgressReporter(mode="json", stream=output)
        reporter.budget({"shared": 3})
        reporter.accept("shared", 1, sys.float_info.max)
        event = json.loads(output.getvalue().splitlines()[-1])
        assert event["completed"] == 1
        assert event["eta_seconds"] is None
        assert event["compatible_eta_seconds"] is None
        assert event["eta_reason"] == "estimate exceeds finite range"
        reporter.accept("shared", 2, 1)
        assert json.loads(output.getvalue().splitlines()[-1])["eta_seconds"] == 0

    def test_equal_measured_and_remaining_work_has_the_same_eta(self, subtests) -> None:
        for count, elapsed in ((2, math.ulp(0.0)), (10**310, 1.0)):
            with subtests.test(count=count, elapsed=elapsed):
                events = []
                reporter = ProgressReporter(mode="none", observer=events.append)
                reporter.budget({"shared": 2 * count})
                reporter.accept("shared", count, elapsed)
                assert events[-1]["eta_seconds"] == elapsed

    def test_native_failure_partial_files_never_advance_completion(self) -> None:
        events = []
        reporter = ProgressReporter(mode="none", observer=events.append)
        reporter.budget({"work": 2})
        with pytest.raises(subprocess.CalledProcessError), reporter.stage("acquisition", phase="current"):
            run_command_live(sys.executable, (COMMAND, "exit", "3"))
        assert events[-1]["event"] == "failed"
        assert events[-1]["completed"] == 0
        assert events[-1]["remaining"] == 2

    def test_checkpoint_path_and_interrupted_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve() / "checkpoint"
            with open_checkpoint(root, {"fixture": "one"}, ("shared",), resume=False) as journal:
                with pytest.raises(ValueError, match="writer"):
                    with open_checkpoint(root, {"fixture": "one"}, ("shared",), resume=True):
                        pytest.fail("concurrent owner accepted")
                with (
                    attribute(os, "rename" if os.name == "nt" else "link", raises(OSError("interrupted commit"))),
                    pytest.raises(OSError, match="interrupted commit"),
                ):
                    journal.accept("shared", {"fixture": True})
                assert journal.read() == {}

    def test_accepted_checkpoint_unit_survives_failed_lookup_and_repeated_accept(self, tmp_path, monkeypatch):
        root = tmp_path.resolve() / "chk"
        with open_checkpoint(root, {}, ("first",), resume=False) as journal:
            journal.accept("first", {"x": 1})
            path = root / "unit-first.json"
            original = path.read_bytes()
            deny_stat_once(monkeypatch, path)
            with pytest.raises(PermissionError, match="metadata unavailable"):
                journal.accept("first", {"x": 2})
            with pytest.raises(ValueError, match="immutable") as caught:
                journal.accept("first", {"x": 2})
            assert isinstance(caught.value.__cause__, FileExistsError)
            assert path.read_bytes() == original
            assert journal.read() == {"first": {"x": 1}}

    def test_checkpoint_initialization_failure_allows_a_fresh_retry(self, tmp_path) -> None:
        root = tmp_path.resolve() / "checkpoint"

        def fail_event_journal(source, destination):
            if destination.name == "events.jsonl":
                raise OSError("cannot publish event journal")
            source.replace(destination)

        with substitute("research_repo_tools.files._replace_path", fail_event_journal), pytest.raises(OSError, match="cannot publish event journal"):
            with open_checkpoint(root, {}, ("shared",), resume=False, events=True):
                pytest.fail("checkpoint opened without its event journal")
        assert not root.exists()
        with open_checkpoint(root, {}, ("shared",), resume=False, events=True) as journal:
            assert journal.read_events() == []

    @pytest.mark.parametrize("persisted", ["complete", "absent", "partial"])
    def test_event_append_after_sync_failure_uses_the_persisted_chain(self, tmp_path, persisted) -> None:
        root = tmp_path.resolve() / "checkpoint"
        events = root / "events.jsonl"
        with open_checkpoint(root, {}, ("shared",), resume=False, events=True) as journal:
            journal.append_event({"trial": 1})
            first = events.read_bytes()
            with attribute(os, "fsync", raises(OSError("disk sync failed"))), pytest.raises(OSError, match="disk sync failed"):
                journal.append_event({"trial": 2})
            # Model which bytes survived the failed sync before retrying on the same handle.
            if persisted == "partial":
                partial = events.read_bytes()[:-1]
                assert partial.startswith(first) and len(partial) > len(first)
                events.write_bytes(partial)
                with pytest.raises(ValueError, match="partial checkpoint event journal"):
                    journal.append_event({"trial": 3})
                assert events.read_bytes() == partial
                return
            if persisted == "absent":
                events.write_bytes(first)
            journal.append_event({"trial": 3})
            assert events.read_bytes().startswith(first)
        with open_checkpoint(root, {}, ("shared",), resume=True, events=True) as journal:
            trials = (1, 2, 3) if persisted == "complete" else (1, 3)
            assert journal.read_events() == [{"trial": trial} for trial in trials]

    def test_checkpoint_resumes_after_long_unit_staging_is_interrupted(self) -> None:
        from research_repo_tools.files import _open_sibling_temporary

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve() / "checkpoint"
            units = ("abcdefghijklmno", "abcdefghijklmnop", "abcdefghijklmnopqrstuv")
            with open_checkpoint(root, {}, units, resume=False) as journal:
                journal.accept(units[0], {"retained": True})
                for name in units:
                    for suffix in (".tmp", ".bak"):
                        fd, staged = _open_sibling_temporary(root / f"unit-{name}.json", suffix)
                        os.close(fd)
                        staged.write_bytes(b"incomplete")
            with open_checkpoint(root, {}, units, resume=True) as journal:
                assert journal.read() == {units[0]: {"retained": True}}
                (root / (".unrelated." + "a" * 24 + ".tmp")).touch()
                with pytest.raises(ValueError, match="unexpected checkpoint entry"):
                    journal.read()
