"""Availability-aware suite plans composed with the complete acquisition engine."""

import json
import os
import re
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from research_repo_tools.benchmark_series import BenchmarkSeries, SeriesBaseline, SeriesHistory, SeriesPair
from research_repo_tools.common_measurement import CompleteMeasurementPlan, DiscoveryPolicy, _plan_document, _prepare_phases, parse_plan
from research_repo_tools.complete_runs import CompletePolicy, CompleteSample, _integer, _sample_document, serialize_policy
from research_repo_tools.evidence import Evidence, Provenance, _object, _string, deterministic_json, sha256
from research_repo_tools.files import portable_spelling
from research_repo_tools.measurement import MeasurementConfig, _strings
from research_repo_tools.measurement_checkpoints import GatedCheckpoint, open_checkpoint
from research_repo_tools.performance_progress import ProgressReporter
from research_repo_tools.prepared_measurement import is_export_executable, retained_size
from research_repo_tools.publication_config import _table
from research_repo_tools.release_discovery import _tag_version, normalize_tag
from research_repo_tools.release_pairs import FirstRelease, ReleasePair
from research_repo_tools.source_exports import CapturedSource, capture_source, export_source
from research_repo_tools.trial_schedule import TrialSchedule, parse_schedule

__all__ = ["AcquisitionSuite", "SuiteMeasurementPlan", "parse_suite_plan", "measure_suites"]

type _Sampler = Callable[[], tuple[tuple[tuple[str, CompleteSample], ...], tuple[tuple[str, Provenance], ...]]]


@dataclass(frozen=True, slots=True)
class AcquisitionSuite:
    """A named benchmark suite with a measurement contract and release availability interval."""

    name: str
    contract: str
    measurement: CompleteMeasurementPlan
    since: str | None = None
    before: str | None = None
    nominal_seconds_per_case: float | None = None
    compilation: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", self.name):
            raise ValueError("suite name must be a lowercase portable slug")
        _string(self.contract, "suite semantic contract")
        compiled = tuple((phase, _strings(command, "compilation command")) for phase, command in self.compilation)
        if compiled and (len(compiled) != 2 or set(dict(compiled)) != {"baseline", "current"}):
            raise ValueError("compilation commands must identify both phases")
        object.__setattr__(self, "compilation", compiled)
        if not isinstance(self.measurement, CompleteMeasurementPlan) or self.measurement.schema != 4 or self.measurement.backend != "export":
            raise ValueError("suite measurement requires schema 4 with backend export")
        for key in ("since", "before"):
            value = getattr(self, key)
            if value is not None and normalize_tag(value) != value:
                raise ValueError("availability bounds require canonical stable tags")
        if self.since is not None and self.before is not None and _tag_version(self.since) >= _tag_version(self.before):
            raise ValueError("availability interval must be nonempty")
        if self.nominal_seconds_per_case is not None:
            from research_repo_tools.criterion import _positive

            seconds = _positive(self.nominal_seconds_per_case, "nominal seconds per case")
            object.__setattr__(self, "nominal_seconds_per_case", seconds)

    def available(self, release: str) -> bool:
        """Use the inclusive since/exclusive before interval for a selected release."""
        version = _tag_version(release)
        return (self.since is None or version >= _tag_version(self.since)) and (self.before is None or version < _tag_version(self.before))

    def decision(self, release: str, source: str) -> dict[str, object]:
        """Record whether the release falls within the suite's declared availability interval."""
        available = self.available(release)
        return {
            "state": "available" if available else "unavailable",
            "reason": "inside declared release interval" if available else "outside declared release interval",
            "since": self.since,
            "before": self.before,
            "release": release,
            "source": json.loads(source),
        }


@dataclass(frozen=True, slots=True)
class SuiteMeasurementPlan:
    """Schema 5: each suite owns a whole paired acquisition/checkpoint unit."""

    suites: tuple[AcquisitionSuite, ...]
    schedule: TrialSchedule | None = None
    outputs: tuple[str, ...] = ()
    preparation_storage_bytes: int = 0
    benchmark_series: BenchmarkSeries | None = None
    history_policy: str = "paired"

    def __post_init__(self) -> None:
        if type(self.preparation_storage_bytes) is not int or self.preparation_storage_bytes < 0:
            raise ValueError("preparation-storage-bytes must be a nonnegative integer")
        suites = tuple(self.suites)
        if not suites or any(not isinstance(item, AcquisitionSuite) for item in suites):  # ty: ignore[redundant-condition-strict]  Validate untyped callers.
            raise ValueError("suite plan requires acquisition suites")
        if len({item.name for item in suites}) != len(suites):
            raise ValueError("suite names must be unique")
        modes = {item.measurement.harness_mode for item in suites}
        if len(modes) != 1:
            raise ValueError("suites must share a harness mode")
        policies = [item.measurement.baseline.policy for item in suites]
        if any((p.statistics, p.confidence_level, p.unit) != (policies[0].statistics, policies[0].confidence_level, policies[0].unit) for p in policies):
            raise ValueError("suites must share statistics, confidence, and units")
        object.__setattr__(self, "suites", suites)
        from research_repo_tools.source_exports import _names

        outputs = tuple(self.outputs)
        _names(None, outputs)
        if self.benchmark_series is not None and set(dict(self.benchmark_series.workloads)) != {suite.name for suite in suites}:
            raise ValueError("series workload inventory must cover every declared suite")
        if self.history_policy not in ("paired", "current-only", "compatible"):
            raise ValueError("unknown history-policy")
        if self.history_policy != "paired" and self.benchmark_series is None:
            raise ValueError("history-policy requires a declared benchmark series")
        if self.history_policy == "current-only" and self.schedule is not None:
            raise ValueError("current-only measurements require an unscheduled schema-5 plan")
        if outputs and self.schedule is None and self.benchmark_series is None:
            raise ValueError("candidate output declarations require a schema-6 schedule")
        if self.schedule is not None and not isinstance(self.schedule, TrialSchedule):
            raise ValueError("invalid trial schedule")
        from pathlib import PurePosixPath

        for name in outputs:
            if PurePosixPath(name).suffix.casefold() not in {".md", ".rst", ".csv", ".svg"}:
                raise ValueError("output exceptions require Markdown, reStructuredText, CSV, or SVG report/document files")
            if any(
                PurePosixPath(portable_spelling(name)).full_match(portable_spelling(pattern))
                for suite in suites
                for pattern in (*suite.measurement.phase_sources("current"), *suite.measurement.harness, *suite.measurement.measurement.workloads)
            ):
                raise ValueError("declared output overlaps measured inputs")
        object.__setattr__(self, "outputs", tuple(sorted(outputs)))

    @property
    def schema(self) -> int:
        """Return the acquisition schema selected by the presence of a trial schedule."""
        return 6 if self.schedule is not None else 5

    def _checkpoint_units(self) -> tuple[str, ...]:
        """Select the stored suite units or the start and completion units for each trial."""
        if self.schedule is None:
            return tuple(suite.name for suite in self.suites)
        names = (f"trial-{index}" for index in range(1, self.schedule.trials + 1))
        return tuple(unit for name in names for unit in (f"started-{name}", name))

    @property
    def backend(self) -> str:
        """Return the source-export backend used for suite acquisition."""
        return "export"

    @property
    def harness_mode(self) -> str:
        """Return the harness mode shared by the declared suites."""
        return self.suites[0].measurement.harness_mode

    @property
    def measurement(self) -> MeasurementConfig:
        """Controller settings; suite-specific identities remain authoritative."""
        first = self.suites[0].measurement.measurement
        return replace(
            first,
            sources=tuple(sorted({p for s in self.suites for p in s.measurement.phase_sources("current")})),
            harness=tuple(sorted({p for s in self.suites for p in s.measurement.harness})),
            workloads=tuple(sorted({p for s in self.suites for p in s.measurement.measurement.workloads})),
        )

    @property
    def sources(self) -> tuple[str, ...]:
        """Return the sorted union of current-phase source patterns across suites."""
        return self.measurement.sources

    @property
    def harness(self) -> tuple[str, ...]:
        """Return the sorted union of harness patterns across suites."""
        return self.measurement.harness

    def decision(self, suite: AcquisitionSuite, phase: str, release: str, source: str, history: SeriesHistory | None) -> dict[str, object]:
        """Derive acquisition and replay eligibility from the same frozen history."""
        decision = suite.decision(release, source)
        if phase == "baseline" and history is not None and self.benchmark_series is not None:
            if history.policy == "compatible":
                decision["history-policy"] = history.policy
            reason = history.omission(suite.name, suite.contract, self.benchmark_series)
            if reason is not None:
                decision.update(state="unavailable", reason=reason)
        return decision

    def required(self, suite: str, phase: str, history: SeriesHistory | None) -> tuple[str, ...]:
        """Retain the entire current inventory and only previously declared matching historical IDs."""
        assert self.benchmark_series is not None
        current = dict(self.benchmark_series.workloads)[suite]
        if phase == "baseline" and history is not None and history.previous is not None:
            prior = set(dict(history.previous.series.workloads).get(suite, ()))
            return tuple(case for case in current if case in prior)
        return current

    def baseline_selection(self, suite: str, history: SeriesHistory | None) -> tuple[str, ...] | None:
        """Require compatible baselines to measure exactly the shared workloads."""
        if self.history_policy != "compatible":
            return None
        if history is None or history.previous is None:
            raise ValueError("compatible baseline discovery requires the predecessor inventory")
        selection = self.required(suite, "baseline", history)
        if not selection:
            raise ValueError("baseline discovery requires a shared workload")
        policy = next(item.measurement.baseline.policy for item in self.suites if item.name == suite)
        if isinstance(policy, CompletePolicy) and policy.expected != selection:
            raise ValueError(f"fixed baseline inventory for {suite} must match the shared workloads")
        return selection

    def validate_release(self, release: str) -> None:
        """Require each available suite's floor without inspecting or acquiring sources."""
        for suite in self.suites:
            if suite.available(release):
                suite.measurement.measurement.validate_release(release)

    def document(self) -> dict[str, Any]:
        """Represent the complete acquisition policy as a schema-versioned JSON-compatible document."""
        return {
            "schema": self.schema,
            **({"history-policy": self.history_policy} if self.history_policy != "paired" else {}),
            **({"schedule": self.schedule.document(), "outputs": list(self.outputs)} if self.schedule else {}),
            **({"benchmark-series": self.benchmark_series.document()} if self.benchmark_series is not None else {}),
            **({"outputs": list(self.outputs)} if self.outputs and self.schedule is None else {}),
            **({"preparation-storage-bytes": self.preparation_storage_bytes} if self.preparation_storage_bytes else {}),
            "suites": [
                {
                    "name": item.name,
                    "contract": item.contract,
                    "measurement": _plan_document(item.measurement),
                    **({"since": item.since} if item.since is not None else {}),
                    **({"before": item.before} if item.before is not None else {}),
                    **({"nominal-seconds-per-case": item.nominal_seconds_per_case} if item.nominal_seconds_per_case is not None else {}),
                    **({"compilation": dict(item.compilation)} if item.compilation else {}),
                }
                for item in self.suites
            ],
        }


def parse_suite_plan(document: dict[str, Any]) -> SuiteMeasurementPlan:
    """Validate the suite declarations and schema-specific schedule and output options."""
    raw = _table(
        document, "suite measurement", {"schema", "suites"}, {"schedule", "outputs", "preparation-storage-bytes", "benchmark-series", "history-policy"}
    )
    if type(raw["schema"]) is not int or raw["schema"] not in {5, 6} or not isinstance(raw["suites"], list):
        raise ValueError("suite measurement requires schema 5 or 6 and a suite array")
    if (raw["schema"] == 6) != ("schedule" in raw) or (raw["schema"] == 5 and "outputs" in raw and "benchmark-series" not in raw):
        raise ValueError("schedule/output declarations require schema 6")
    suites = []
    for value in raw["suites"]:
        item = _table(value, "suite", {"name", "contract", "measurement"}, {"since", "before", "nominal-seconds-per-case", "compilation"})
        from research_repo_tools.criterion import _positive

        suites.append(
            AcquisitionSuite(
                _string(item["name"], "suite name"),
                _string(item["contract"], "semantic contract"),
                parse_plan(_object(item["measurement"], "suite measurement")),
                _string(item["since"], "since") if "since" in item else None,
                _string(item["before"], "before") if "before" in item else None,
                _positive(item["nominal-seconds-per-case"], "nominal seconds per case") if "nominal-seconds-per-case" in item else None,
                tuple((phase, _strings(command, "compilation command")) for phase, command in _object(item.get("compilation", {}), "compilation").items()),
            )
        )
    return SuiteMeasurementPlan(
        tuple(suites),
        parse_schedule(raw["schedule"]) if "schedule" in raw else None,
        _strings(raw.get("outputs", []), "outputs", nonempty=False),
        _integer(raw.get("preparation-storage-bytes", 0), "preparation-storage-bytes"),
        BenchmarkSeries.parse(raw["benchmark-series"]) if "benchmark-series" in raw else None,
        _string(raw.get("history-policy", "paired"), "history policy"),
    )


def _checked_executables(suite: AcquisitionSuite, active: tuple[str, ...]) -> dict[str, str]:
    """Only reuse when discovery and sampling name the same in-export program."""
    if not suite.compilation:
        return {}
    programs = {}
    for phase in active:
        selected = suite.measurement.baseline if phase == "baseline" else suite.measurement.current
        program = selected.command[0]
        if not is_export_executable(program) or not isinstance(selected.policy, DiscoveryPolicy):
            return {}
        if any(command.cwd != "." or command.command[0] != program for command in selected.policy.discovery.suites):
            return {}
        programs[phase] = program
    return programs


def _source_record(source: Provenance) -> dict[str, object]:
    return {"revision": source.revision, "source_sha256": source.source_sha256, "harness_sha256": source.harness_sha256, "context": dict(source.context)}


def _environment_digest() -> str:
    """Ignore only documented shell/terminal/SSH session bookkeeping, never prefixes."""
    ignored = {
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
    }
    return sha256(deterministic_json({key: value for key, value in os.environ.items() if key not in ignored}))


def _acquisition_guard(
    captures: Mapping[str, CapturedSource], verify: Callable[[], None] | None, *, context: str = "acquisition"
) -> tuple[str, Callable[[], None]]:
    """Bind the checkpoint environment and recheck all inputs at every acquisition boundary."""
    ambient = _environment_digest()

    def unchanged() -> None:
        if verify is not None:
            verify()
        for source in captures.values():
            source.verify()
        if _environment_digest() != ambient:
            raise ValueError(f"{context} environment changed")

    return ambient, unchanged


def _retain_failed_phase(phase: str, started: int, directory: Path, error: BaseException, emit: Callable[[dict[str, Any]], None]) -> None:
    from research_repo_tools.trial_recovery import capture_failed_output

    emit(
        {
            "kind": "phase-failed",
            "phase": phase,
            "started_ns": started,
            "at_ns": time.time_ns(),
            "reason": type(error).__name__,
            "output": capture_failed_output(directory),
        }
    )


def measure_suites(
    root: Path,
    plan: SuiteMeasurementPlan,
    pair: ReleasePair,
    *,
    working_tree: bool = False,
    checkpoint: Path | GatedCheckpoint | None = None,
    resume: bool = False,
    progress: ProgressReporter | None = None,
    verify: Callable[[], None] | None = None,
) -> Evidence:
    """Resolve availability before native commands and resume whole complete units."""
    reporter = ProgressReporter() if progress is None else progress
    try:
        if isinstance(pair, SeriesPair) and pair.history.selection(plan, pair.current) != pair:
            raise ValueError("paired measurement differs from the prepared series selection")
        if plan.schedule is not None:
            from research_repo_tools.scheduled_runs import measure_schedule

            return measure_schedule(root, plan, pair, working_tree=working_tree, checkpoint=checkpoint, resume=resume, progress=reporter, verify=verify)
        return _measure_suites(root, plan, pair, working_tree=working_tree, checkpoint=checkpoint, resume=resume, progress=reporter, verify=verify)
    except BaseException as error:
        reporter._failed(error)
        raise


def _measure_suites(
    root: Path,
    plan: SuiteMeasurementPlan,
    pair: ReleasePair | FirstRelease | SeriesBaseline,
    *,
    working_tree: bool = False,
    checkpoint: Path | GatedCheckpoint | None = None,
    resume: bool = False,
    progress: ProgressReporter | None = None,
    verify: Callable[[], None] | None = None,
    phase_order: tuple[str, ...] = ("baseline", "current"),
    on_phase: Callable[[str, str, int, int], None] | None = None,
    asserted_units: tuple[dict[str, Any], ...] = (),
    reuse_assertions: bool = False,
    retained_units: tuple[dict[str, Any], ...] = (),
    on_prepared: Callable[[dict[str, dict[str, Provenance]]], None] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> Evidence:
    """Resolve availability before native commands and resume whole complete units."""
    from research_repo_tools.suite_runs import SuiteRunMode, parse_suite_run, validate_unit

    if resume and checkpoint is None:
        raise ValueError("resume requires an explicit checkpoint path")
    series = isinstance(pair, (SeriesBaseline, SeriesPair))
    if series != (plan.benchmark_series is not None):
        raise ValueError("series measurements require their independently prepared series selection")
    first = not isinstance(pair, ReleasePair)
    if first and (plan.schedule is not None or not working_tree):
        raise ValueError("first-release acquisition requires one working-tree acquisition without a trial schedule")
    if first:
        phase_order = ("current",)
    reporter = ProgressReporter() if progress is None else progress
    with reporter.stage("availability"):
        captures = {
            **({"baseline": capture_source(root, pair.baseline)} if isinstance(pair, ReleasePair) else {}),
            "current": capture_source(root, "HEAD" if working_tree else pair.current, working_tree=working_tree),
        }
        if isinstance(pair, SeriesPair) and pair.history.predecessor != (pair.baseline, captures["baseline"].revision):
            raise ValueError("local baseline tag differs from the published series predecessor")
        # A prospective label is an independent assertion, but must also match
        # the ORIGINAL captured package metadata, never the overlaid harness.
        if working_tree:
            from research_repo_tools.release_metadata import read_package_info

            with tempfile.TemporaryDirectory(prefix="research-availability-") as temporary:
                with export_source(captures["current"], Path(temporary).resolve() / "source") as original:
                    if "v" + read_package_info(original).version != pair.current:
                        raise ValueError("working-tree availability label differs from original package version")
        history = pair.history if isinstance(pair, (SeriesBaseline, SeriesPair)) else None
        decisions = {
            suite.name: {phase: plan.decision(suite, phase, getattr(pair, phase), capture.provenance(), history) for phase, capture in captures.items()}
            for suite in plan.suites
        }
    envelope = tuple(
        (
            phase,
            Provenance(
                capture.revision,
                capture.identity,
                context=(
                    *([("benchmark-series-selection", pair.history.context_value())] if isinstance(pair, (SeriesBaseline, SeriesPair)) else []),
                    ("release", getattr(pair, phase)),
                    ("source-export", capture.provenance()),
                    ("mode", "working-tree" if capture.working_tree else "tag"),
                ),
            ),
        )
        for phase, capture in captures.items()
    )
    ambient, unchanged = _acquisition_guard(captures, verify)

    with ExitStack() as stack:
        identity: dict[str, object] = {
            "declaration": plan.document(),
            "sources": {phase: capture.provenance() for phase, capture in captures.items()},
            "releases": {phase: getattr(pair, phase) for phase in captures},
            "availability": decisions,
            **({"series-selection": pair.history.document()} if isinstance(pair, (SeriesBaseline, SeriesPair)) else {}),
            "environment-sha256": ambient,
        }
        journal = None
        retained: dict[str, dict[str, object]] = {}
        if checkpoint is not None:
            with reporter.stage("checkpoint"):
                journal = stack.enter_context(open_checkpoint(checkpoint, identity, plan._checkpoint_units(), resume=resume))
                retained = journal.read()
        if retained_units:
            if journal is not None or reuse_assertions:
                raise ValueError("retained suite units require a single external checkpoint owner")
            retained = {unit["name"]: unit for unit in retained_units}
        if reuse_assertions:
            if journal is not None or not asserted_units:
                raise ValueError("retained assertions require a complete independent unit set without a checkpoint")
            retained = {unit["name"]: unit for unit in asserted_units}
        exports_root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="research-suites-"))).resolve()
        prepared: dict[str, tuple[dict[str, CompletePolicy], dict[str, Provenance]]] = {}
        samplers: dict[str, tuple[ExitStack, _Sampler]] = {}
        remaining_storage = plan.preparation_storage_bytes
        counts: dict[str, int] = {}
        inventory = {(suite.name, phase): 0 for suite in plan.suites for phase in captures}
        nominal: float | None = 0.0
        ownership: dict[str, set[str]] = {"baseline": set(), "current": set()}

        active_phases = {suite.name: tuple(phase for phase in captures if decisions[suite.name][phase]["state"] == "available") for suite in plan.suites}
        checked = {suite.name: _checked_executables(suite, active_phases[suite.name]) for suite in plan.suites} if plan.preparation_storage_bytes else {}

        required_phases = {"current"} if plan.history_policy == "compatible" else set(captures)
        if plan.benchmark_series is not None and any(not required_phases.issubset(active) for active in active_phases.values()):
            raise ValueError("series workload contract requires every declared suite in each selected phase")

        selections = {name: plan.baseline_selection(name, history) for name, phases in active_phases.items() if "baseline" in phases}

        def prepare(
            suite: AcquisitionSuite,
            resources: ExitStack,
        ) -> tuple[dict[str, CompletePolicy], dict[str, Provenance], _Sampler]:
            active = active_phases[suite.name]
            directories = {phase: exports_root / f"{suite.name}-{phase}" for phase in captures}
            for phase, capture in captures.items():
                if phase in active or (phase == "current" and suite.measurement.harness_mode == "common"):
                    directories[phase] = resources.enter_context(export_source(capture, directories[phase]))

            def accepted_sample(phase: str, sample: CompleteSample, elapsed: float) -> None:
                policy, source = prepared[suite.name][0][phase], prepared[suite.name][1][phase]
                reporter.accept(_work_class(suite, source, policy), len(sample.cases), elapsed)

            return _prepare_phases(
                directories.get("baseline"),
                directories["current"],
                suite.measurement,
                pair,
                captured_sources=captures,
                working_tree=working_tree,
                verify=unchanged,
                active=active,
                progress=reporter,
                compilation=dict(suite.compilation),
                baseline_selection=selections.get(suite.name),
                checked_executables=checked.get(suite.name),
                on_sample=accepted_sample,
                phase_order=phase_order,
                on_phase=(lambda phase, start, end: on_phase(suite.name, phase, start, end)) if on_phase is not None else None,
                on_phase_start=(lambda phase, start: on_event({"kind": "phase-start", "phase": phase, "at_ns": start})) if on_event else None,
                on_phase_sample=(
                    lambda phase, sample, source, start, end: on_event(
                        {
                            "kind": "phase-complete",
                            "phase": phase,
                            "started_ns": start,
                            "finished_ns": end,
                            "sample": _sample_document(sample),
                            "source": _source_record(source),
                        }
                    )
                )
                if on_event
                else None,
                on_phase_failure=(lambda phase, start, directory, error: _retain_failed_phase(phase, start, directory, error, on_event)) if on_event else None,
            )

        # Discover and gate every suite before timing. Surplus exports are
        # released immediately and can be prepared again one suite at a time.
        for suite in plan.suites:
            reporter.suite = suite.name
            if not active_phases[suite.name]:
                continue
            with ExitStack() as resources:
                policies, declared, acquire = prepare(suite, resources)
                if plan.benchmark_series is not None:
                    if any(tuple(sorted(policy.expected)) != plan.required(suite.name, phase, history) for phase, policy in policies.items()):
                        raise ValueError(f"series workload inventory differs for {suite.name}")
                if suite.name not in retained and checked.get(suite.name, "") and remaining_storage:
                    used = 0
                    for phase in captures:
                        directory = exports_root / f"{suite.name}-{phase}"
                        if not directory.exists():
                            continue
                        size = retained_size(directory, remaining_storage - used)
                        if size is None:
                            break
                        used += size
                    else:
                        remaining_storage -= used
                        owned = resources.pop_all()
                        stack.callback(owned.close)
                        samplers[suite.name] = owned, acquire
            prepared[suite.name] = policies, declared
            for phase, policy in policies.items():
                if ownership[phase] & set(policy.expected):
                    raise ValueError(f"duplicate benchmark ownership in {phase}: {sorted(ownership[phase] & set(policy.expected))}")
                ownership[phase].update(policy.expected)
                key = _work_class(suite, declared[phase], policy)
                counts[key] = counts.get(key, 0) + len(policy.expected)
                inventory[(suite.name, phase)] = len(policy.expected)
                if suite.nominal_seconds_per_case is None:
                    nominal = None
                elif nominal is not None:
                    nominal += len(policy.expected) * suite.nominal_seconds_per_case
        reporter.budget(counts, nominal, inventory=inventory)

        def check_unit(suite: AcquisitionSuite, unit: dict[str, Any]) -> None:
            validate_unit(unit, suite, decisions[suite.name], prepared.get(suite.name, ({}, {}))[1], baseline_selection=selections.get(suite.name))

        if asserted_units:
            if [unit.get("name") for unit in asserted_units] != [suite.name for suite in plan.suites]:
                raise ValueError("asserted unit inventory differs")
            for suite, unit in zip(plan.suites, asserted_units, strict=True):
                check_unit(suite, unit)
        # Validate every retained unit before accepting or measuring any work.
        for suite in plan.suites:
            if suite.name in retained:
                with reporter.stage("checkpoint", suite=suite.name):
                    check_unit(suite, retained[suite.name])
        if on_prepared is not None:
            on_prepared({suite.name: prepared.get(suite.name, ({}, {}))[1] for suite in plan.suites})
        units = []
        for suite in plan.suites:
            reporter.suite = suite.name
            unit: dict[str, object] | None = retained.get(suite.name)
            reused = unit is not None
            started = time.time_ns()
            elapsed_started = reporter.clock()
            if unit is None:
                session = uuid.uuid4().hex
                if on_event is not None:
                    on_event({"kind": "suite-start", "suite": suite.name, "session": session, "at_ns": started})
                measurements: tuple[tuple[str, CompleteSample], ...] = ()
                sources: tuple[tuple[str, Provenance], ...] = ()
                if suite.name in samplers:
                    resources, acquire = samplers.pop(suite.name)
                    with resources:
                        measurements, sources = acquire()
                elif suite.name in prepared:
                    # Rebuild only missing units, one suite at a time. Bind the
                    # new sampler to the inventory/provenance checked above.
                    with ExitStack() as resources:
                        policies, declared, acquire = prepare(suite, resources)
                        if (policies, declared) != prepared[suite.name]:
                            raise ValueError(f"{suite.name} preparation changed before measurement")
                        measurements, sources = acquire()
                unit = {
                    "name": suite.name,
                    "contract": suite.contract,
                    "availability": decisions[suite.name],
                    "session": session,
                    "started_ns": started,
                    "finished_ns": time.time_ns(),
                    "observations": {
                        phase: {"sample": _sample_document(sample), "source": _source_record(dict(sources)[phase])} for phase, sample in measurements
                    },
                }
                check_unit(suite, unit)
                unchanged()
                if on_event is not None:
                    on_event({"kind": "suite-complete", "unit": unit})
                if journal:
                    with reporter.stage("checkpoint", suite=suite.name):
                        journal.accept(suite.name, unit)
            units.append(unit)
            if reused and suite.name in prepared:
                policies, declared = prepared[suite.name]
                count = sum(len(policy.expected) for policy in policies.values())
                elapsed = reporter.clock() - elapsed_started
                for phase, policy in policies.items():
                    reporter.state, reporter.phase = "checkpoint", phase
                    reporter.accept(_work_class(suite, declared[phase], policy), len(policy.expected), elapsed * len(policy.expected) / count, retained=reused)
        unchanged()
        mode = SuiteRunMode.SERIES_BASELINE if isinstance(pair, SeriesBaseline) else SuiteRunMode.FIRST_RELEASE if first else SuiteRunMode.PAIRED
        schema = mode.value
        result = Evidence(
            deterministic_json({"schema": schema, "declaration": plan.document(), "units": units, "reused": sorted(retained)}),
            schema,
            envelope,
        )
        parse_suite_run(result)
        reporter.state = "retention"
        reporter.emit("acquisition-complete", force=True)
        return result


def _work_class(suite: AcquisitionSuite, source: Provenance, policy: CompletePolicy) -> str:
    context = dict(source.context)
    fields = _comparison_fields(suite)
    compatible = {field: context.get(field.removeprefix("context.")) if field.startswith("context.") else getattr(source, field) for field in fields}
    return sha256(
        deterministic_json(
            {
                "contract": suite.contract,
                "compatible": compatible,
                "compilation": dict(suite.compilation).get(context["phase"]),
                "unknown-observation": (suite.name, context["phase"]) if any(value is None for value in compatible.values()) else None,
                "sampling": serialize_policy(policy).decode(),
            }
        )
    )


def _comparison_fields(suite: AcquisitionSuite) -> tuple[str, ...]:
    """The same observed identities bound ratio eligibility and timing estimates."""
    return tuple(sorted({*suite.measurement.measurement.compatible, "context.host", "context.environment", "context.workload-sha256", "context.command"}))
