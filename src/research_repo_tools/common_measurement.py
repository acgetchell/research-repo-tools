"""Common-harness plans composed with the existing measurement/worktree engine."""

import json
import os
import time
from collections import ChainMap
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Never, overload

from research_repo_tools.benchmark_series import SeriesBaseline, SeriesPair
from research_repo_tools.complete_runs import (
    RUN_SCHEMA,
    RUN_SCHEMA_V2,
    RUN_SCHEMA_V3,
    CompletePolicy,
    CompleteRun,
    CompleteSample,
    PerCaseCounts,
    RunSeries,
    UniformCount,
    _array,
    _integer,
    _SampleSettings,
    collect_complete_sample,
    serialize_policy,
    serialize_run,
    validate_run_evidence,
)
from research_repo_tools.criterion import _positive, _statistic, _unit
from research_repo_tools.criterion_inventory import (
    DiscoveryPlan,
    _environment,
    _environment_value,
    _overlay_environment,
    _parse_discovery,
    discover_inventory,
    parse_inventory,
    serialize_inventory,
)
from research_repo_tools.evidence import Evidence, Provenance, _digest, _load_json, _object, _string, compare_provenance, fingerprint_files
from research_repo_tools.files import _glob_paths
from research_repo_tools.measurement import MeasurementConfig, _strings, capture_provenance
from research_repo_tools.performance_progress import ProgressReporter
from research_repo_tools.prepared_measurement import executable_digest, executable_identity, private_environment
from research_repo_tools.process import ExecutableNotFoundError, resolve_executable, run_command_live
from research_repo_tools.publication import _inventory, _path
from research_repo_tools.publication_config import _table
from research_repo_tools.release_pairs import FirstRelease, ReleasePair
from research_repo_tools.source_exports import CapturedSource, _files, verify_export
lazy from research_repo_tools.criterion_baselines import FreshAndSaved, FreshOnly
lazy from research_repo_tools.scheduled_runs import ScheduledRun
lazy from research_repo_tools.suite_measurement import SuiteMeasurementPlan
lazy from research_repo_tools.suite_runs import SuiteRun

__all__ = [
    "CompleteMeasurementPlan",
    "CommonHarnessPlan",
    "DiscoveredSeries",
    "DiscoveryPolicy",
    "MeasurementPhase",
    "measure_prepared_pair",
    "validate_run_policy",
]

_RUN_SCHEMA_BY_PLAN = {2: RUN_SCHEMA, 3: RUN_SCHEMA_V2, 4: RUN_SCHEMA_V3}


@dataclass(frozen=True, slots=True)
class DiscoveredSeries:
    """Select semantic IDs with case-sensitive shell globs; row keys are the IDs."""

    name: str
    phase: str
    include: tuple[str, ...]
    exclude: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _string(self.name, "series name")
        if self.phase not in {"baseline", "current"}:
            raise ValueError("series phase must be baseline or current")
        object.__setattr__(self, "include", _strings(self.include, "include"))
        object.__setattr__(self, "exclude", _strings(self.exclude, "exclude", nonempty=False))

    def resolve(self, expected: tuple[str, ...]) -> RunSeries:
        """Select expected workload IDs in inventory order by applying include and exclude patterns."""
        rows = tuple(
            (identity, identity)
            for identity in expected
            if any(fnmatchcase(identity, pattern) for pattern in self.include) and not any(fnmatchcase(identity, pattern) for pattern in self.exclude)
        )
        return RunSeries(self.name, self.phase, rows)


@dataclass(frozen=True, slots=True)
class DiscoveryPolicy(_SampleSettings):
    """Validated sample requirements whose exact IDs come from native discovery."""

    discovery: DiscoveryPlan

    def __post_init__(self) -> None:
        super().__post_init__()
        if not isinstance(self.discovery, DiscoveryPlan):
            raise TypeError("discovery policy requires a DiscoveryPlan")

    def resolve(self, expected: tuple[str, ...], *, selection: tuple[str, ...] | None = None) -> CompletePolicy:
        """Bind the complete discovery result or a verified historical selection."""
        sampling = self.sampling
        if selection is not None:
            selected = set(selection)
            if missing := selected - set(expected):
                raise ValueError(f"baseline discovery omits required IDs: {sorted(missing)}")
            if isinstance(sampling, PerCaseCounts):
                counts = dict(sampling.assignments)
                if missing := selected - counts.keys():
                    raise ValueError(f"sample count inventory differs: missing={sorted(missing)}")
                sampling = PerCaseCounts(tuple((name, counts[name]) for name in selection))
            expected = selection
        return CompletePolicy(expected, statistics=self.statistics, confidence_level=self.confidence_level, unit=self.unit, sampling=sampling)


@dataclass(frozen=True, slots=True)
class MeasurementPhase:
    """Commands, environment, and workload policy for one side of a benchmark run."""

    command: tuple[str, ...]
    gate: tuple[str, ...]
    policy: CompletePolicy | DiscoveryPolicy
    environment: tuple[tuple[str, str], ...] = ()
    sources: tuple[str, ...] | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        for key in ("command", "gate"):
            if isinstance(getattr(self, key), str):
                raise ValueError(f"{key} must be an argument vector")
            object.__setattr__(self, key, _strings(list(getattr(self, key)), key))
        if not isinstance(self.policy, CompletePolicy | DiscoveryPolicy):
            raise TypeError("phase requires a completeness policy")
        object.__setattr__(self, "environment", _environment(self.environment))
        if self.sources is not None:
            object.__setattr__(self, "sources", _strings(self.sources, "phase sources"))


@dataclass(frozen=True, slots=True)
class _LegacyAcquisition:
    """Implicit common harness and worktrees, with schema-owned sampling rules."""

    schema: Literal[2, 3]


@dataclass(frozen=True, slots=True)
class _ExplicitAcquisition:
    """Schema 4 binds the measured workloads and raw evidence to a specific backend."""

    backend: Literal["export", "worktree"]
    harness_mode: Literal["common", "independent"]
    workloads: tuple[str, ...]
    raw_files: tuple[str, ...]
    saved_sample: str | None


type _Acquisition = _LegacyAcquisition | _ExplicitAcquisition


def _required_context(
    probes: tuple[tuple[str, tuple[str, ...]], ...], dependencies: tuple[tuple[str, str], ...], records: tuple[tuple[str, str], ...]
) -> set[str]:
    return {
        *(f"context.tool.{name}" for name, _ in probes),
        *(f"context.dependency.{name}" for name, _ in (*dependencies, *records)),
        *(f"context.dependency-record.{name}" for name, _ in records),
    }


@dataclass(frozen=True, slots=True)
class CompleteMeasurementPlan:
    """A two-phase acquisition plan with its harness mode, collection backend, and reported series."""

    measurement: MeasurementConfig
    baseline: MeasurementPhase
    current: MeasurementPhase
    series: tuple[RunSeries | DiscoveredSeries, ...]
    schema: int = field(default=4, kw_only=True)
    harness_mode: str = field(kw_only=True)
    backend: str = field(kw_only=True)
    raw_files: tuple[str, ...] = field(default=("tukey.json",), kw_only=True)
    saved_sample: str | None = field(default=None, kw_only=True)
    sample_names: FreshOnly | FreshAndSaved = field(init=False, repr=False, compare=False)
    acquisition: _Acquisition = field(init=False, repr=False, compare=False)

    def _acquisition(self) -> _Acquisition:
        if type(self.schema) is not int or self.schema not in (2, 3, 4):
            raise ValueError("common measurement schema must be integer 2, 3, or 4")
        if self.schema == 2 or self.schema == 3:
            if self.harness_mode != "common":
                raise ValueError("independent harness mode requires measurement schema 4")
            if any(phase.sources is not None for phase in (self.baseline, self.current)):
                raise ValueError("phase source declarations require measurement schema 4")
            if self.raw_files or self.saved_sample is not None:
                raise ValueError("raw files and saved samples require measurement schema 4")
            if self.backend != "worktree" or self.measurement.workloads:
                raise ValueError("explicit backend or workloads require measurement schema 4")
            return _LegacyAcquisition(self.schema)
        if self.harness_mode not in ("common", "independent") or self.backend not in ("export", "worktree"):
            raise ValueError("invalid harness mode or source backend")
        if not self.measurement.workloads:
            raise ValueError("measurement schema 4 requires nonempty workloads")
        from research_repo_tools.criterion_baselines import _raw_files

        raw_files = tuple(self.raw_files)
        _raw_files(("benchmark.json", "estimates.json", "sample.json", *raw_files))
        return _ExplicitAcquisition(self.backend, self.harness_mode, self.measurement.workloads, tuple(sorted(raw_files)), self.saved_sample)

    def __post_init__(self) -> None:
        if not isinstance(self.measurement, MeasurementConfig) or any(not isinstance(phase, MeasurementPhase) for phase in (self.baseline, self.current)):  # ty: ignore[redundant-condition-strict]  Runtime boundary also protects untyped callers.
            raise TypeError("common plan requires measurement settings and two phases")
        acquisition = self._acquisition()
        object.__setattr__(self, "acquisition", acquisition)
        object.__setattr__(self, "raw_files", acquisition.raw_files if isinstance(acquisition, _ExplicitAcquisition) else ())
        names = FreshOnly(self.measurement.sample) if self.saved_sample is None else FreshAndSaved(self.measurement.sample, self.saved_sample)
        object.__setattr__(self, "sample_names", names)
        if "harness_sha256" not in self.measurement.compatible:
            raise ValueError("common plan must require harness_sha256 compatibility")
        if not self.measurement.probes:
            raise ValueError("common plan requires at least one toolchain version probe")
        records = self.measurement.dependency_records
        if records and (self.schema != 4 or self.harness_mode != "common" or self.backend != "export"):
            raise ValueError("dependency-records require a schema-4 common exported harness")
        required = _required_context(self.measurement.probes, self.measurement.dependencies, records)
        if isinstance(acquisition, _ExplicitAcquisition):
            required.add("context.harness-modes")
        if not required <= set(self.measurement.compatible):
            raise ValueError("common plan requires compatibility for all declared tools and dependencies")
        if any(not isinstance(series, RunSeries | DiscoveredSeries) for series in self.series):
            raise TypeError("plan series must be RunSeries or DiscoveredSeries instances")
        if not self.series or len({series.name for series in self.series}) != len(self.series):
            raise ValueError("plan series must have unique names")
        for series in self.series:
            policy = getattr(self, series.phase).policy
            if isinstance(policy, CompletePolicy) and isinstance(series, RunSeries) and any(full_id not in policy.expected for _, full_id in series.rows):
                raise ValueError("series refers to an unexpected benchmark")
        left, right = self.baseline.policy, self.current.policy
        if (
            isinstance(acquisition, _LegacyAcquisition)
            and acquisition.schema == 2
            and (not isinstance(left.sampling, UniformCount) or left.sampling != right.sampling)
        ):
            raise ValueError("schema-2 phases must share a uniform sample count")
        if (left.statistics, left.confidence_level, left.unit) != (right.statistics, right.confidence_level, right.unit):
            raise ValueError("phases must share statistics, confidence and unit")
        object.__setattr__(self, "series", tuple(self.series))

    @property
    def sources(self) -> tuple[str, ...]:
        """Return the shared source patterns from the measurement declaration."""
        return self.measurement.sources

    @property
    def harness(self) -> tuple[str, ...]:
        """Return the declared harness patterns used to identify measurement code."""
        return self.measurement.harness

    def phase_sources(self, phase: str) -> tuple[str, ...]:
        """Select truthful compiler inputs without changing common harness roles."""
        if phase not in {"baseline", "current"}:
            raise ValueError("source phase must be baseline or current")
        selected = (self.baseline if phase == "baseline" else self.current).sources
        return self.sources if selected is None else selected


@dataclass(frozen=True, slots=True)
class CommonHarnessPlan(CompleteMeasurementPlan):
    """Older constructor defaults; acquisition mechanics are shared."""

    schema: int = field(default=2, kw_only=True)
    harness_mode: str = field(default="common", kw_only=True)
    backend: str = field(default="worktree", kw_only=True)
    raw_files: tuple[str, ...] = field(default=(), kw_only=True)


def parse_plan(document: dict[str, Any]) -> CompleteMeasurementPlan:
    """Validate a versioned measurement plan before selecting its harness and acquisition backend."""
    raw = _table(
        document,
        "common measurement",
        {"schema", "sources", "harness", "phases", "series"},
        {
            "criterion-dir",
            "sample",
            "sample-count",
            "statistics",
            "confidence-level",
            "unit",
            "timeout",
            "probes",
            "dependencies",
            "dependency-records",
            "context",
            "compatible",
            "minimum-release",
            "workloads",
            "harness-mode",
            "backend",
            "raw-files",
            "saved-sample",
        },
    )
    phases = _object(raw["phases"], "phases", {"baseline", "current"})
    schema = _integer(raw["schema"], "common measurement schema")
    if schema not in (2, 3, 4):
        raise ValueError("common measurement schema must be integer 2, 3, or 4")
    if schema == 4 and not {"harness-mode", "backend"} <= raw.keys():
        raise ValueError("schema 4 requires explicit harness-mode and backend")
    parsed = {}
    for name, data in phases.items():
        phase = _table(
            data,
            name,
            {"command", "gate"},
            {"expected", "discovery", "environment"} | ({"sample-counts"} if schema >= 3 else set()) | ({"sample-count", "sources"} if schema == 4 else set()),
        )
        if ("expected" in phase) == ("discovery" in phase):
            raise ValueError("phase requires exactly one of expected or discovery")
        phase_settings = ChainMap(phase, raw)
        if "sample-counts" in phase and "sample-count" in phase_settings:
            raise ValueError("choose exactly one of shared sample-count or phase sample-counts")
        sampling = (
            PerCaseCounts(tuple((key, _integer(value, "sample count")) for key, value in _object(phase["sample-counts"], "sample counts").items()))
            if "sample-counts" in phase
            else UniformCount(_integer(phase_settings.get("sample-count", 100), "sample count"))
        )
        statistics = tuple(_statistic(item) for item in _array(raw.get("statistics", ["mean", "median"]), "statistics"))
        confidence_level = _positive(raw.get("confidence-level", 0.95), "confidence level")
        unit = _unit(raw.get("unit", "ns"))
        policy = (
            CompletePolicy(_strings(phase["expected"], "expected"), sampling=sampling, statistics=statistics, confidence_level=confidence_level, unit=unit)
            if "expected" in phase
            else DiscoveryPolicy(_parse_discovery(phase["discovery"]), sampling=sampling, statistics=statistics, confidence_level=confidence_level, unit=unit)
        )
        parsed[name] = MeasurementPhase(
            _strings(phase["command"], "command"),
            _strings(phase["gate"], "gate"),
            policy,
            tuple((key, _environment_value(value)) for key, value in _object(phase.get("environment", {}), "environment").items()),
            sources=_strings(phase["sources"], "phase sources") if "sources" in phase else None,
        )
    if not isinstance(raw["series"], list):
        raise ValueError("series must be an array of tables")
    series: list[RunSeries | DiscoveredSeries] = []
    for value in raw["series"]:
        item = _table(value, "series", {"name", "phase"}, {"rows", "select"})
        if ("rows" in item) == ("select" in item):
            raise ValueError("series requires exactly one of rows or select")
        if "select" in item:
            selection = _table(item["select"], "series selection", {"include"}, {"exclude"})
            series.append(
                DiscoveredSeries(
                    _string(item["name"], "name"),
                    _string(item["phase"], "phase"),
                    _strings(selection["include"], "include"),
                    _strings(selection.get("exclude", []), "exclude", nonempty=False),
                )
            )
            continue
        series.append(
            RunSeries(
                _string(item["name"], "name"),
                _string(item["phase"], "phase"),
                tuple((key, _string(value, "full ID")) for key, value in _object(item["rows"], "rows").items()),
            )
        )
    probes = tuple((key, _strings(value, "probe")) for key, value in _object(raw.get("probes", {}), "probes").items())
    dependencies = tuple((key, _string(value, "dependency")) for key, value in _object(raw.get("dependencies", {}), "dependencies").items())
    records = tuple((key, _string(value, "lockfile")) for key, value in _object(raw.get("dependency-records", {}), "dependency-records").items())
    required = {"harness_sha256"} | _required_context(probes, dependencies, records)
    if schema == 4:
        required.add("context.harness-modes")
    compatible = tuple(sorted(required | set(_strings(raw.get("compatible", []), "compatible", nonempty=False))))
    config = MeasurementConfig(
        parsed["current"].command,
        _strings(raw["sources"], "sources"),
        _strings(raw["harness"], "harness"),
        _string(raw.get("criterion-dir", "target/criterion"), "criterion-dir"),
        _string(raw.get("sample", "new"), "sample"),
        timeout=_integer(raw.get("timeout", 7200), "timeout"),
        probes=probes,
        dependencies=dependencies,
        dependency_records=records,
        context=tuple((key, _string(value, "context")) for key, value in _object(raw.get("context", {}), "context").items()),
        compatible=compatible,
        minimum_release=_string(raw["minimum-release"], "minimum-release") if "minimum-release" in raw else None,
        workloads=_strings(raw.get("workloads", []), "workloads", nonempty=False),
    )
    if schema != 4 and {"workloads", "harness-mode", "backend", "raw-files", "saved-sample"} & raw.keys():
        raise ValueError("explicit acquisition settings require measurement schema 4")
    plan_type = CompleteMeasurementPlan if schema == 4 else CommonHarnessPlan
    return plan_type(
        config,
        parsed["baseline"],
        parsed["current"],
        tuple(series),
        schema=schema,
        harness_mode=_string(raw.get("harness-mode", "common"), "harness-mode"),
        backend=_string(raw.get("backend", "export" if schema == 4 else "worktree"), "backend"),
        raw_files=_strings(raw.get("raw-files", ["tukey.json"] if schema == 4 else []), "raw-files", nonempty=False),
        saved_sample=_string(raw["saved-sample"], "saved-sample") if "saved-sample" in raw else None,
    )


def _declaration(plan: CompleteMeasurementPlan) -> str:
    """Bind acquisition settings absent from older provenance to the measured run."""
    config = plan.measurement
    if isinstance(plan.acquisition, _ExplicitAcquisition):
        return json.dumps(_plan_document(plan), sort_keys=True, ensure_ascii=False)
    return json.dumps(
        {
            "schema": "research-repo-tools/measurement-declaration/v1",
            "sources": config.sources,
            "harness": config.harness,
            "probes": config.probes,
            "dependencies": config.dependencies,
            "criterion-dir": config.criterion_dir,
            "sample": config.sample,
            "discovery": {
                phase: asdict(selected.policy.discovery)
                for phase in ("baseline", "current")
                if isinstance((selected := getattr(plan, phase)).policy, DiscoveryPolicy)
            },
        },
        sort_keys=True,
        ensure_ascii=False,
    )


def _series(plan: CompleteMeasurementPlan, policies: dict[str, CompletePolicy]) -> tuple[RunSeries, ...]:
    return tuple(item.resolve(policies[item.phase].expected) if isinstance(item, DiscoveredSeries) else item for item in plan.series if item.phase in policies)


@overload
def validate_run_policy(evidence: Evidence, plan: CompleteMeasurementPlan, *, release: bool = False) -> CompleteRun: ...


@overload
def validate_run_policy(evidence: Evidence, plan: SuiteMeasurementPlan, *, release: bool = False) -> SuiteRun | ScheduledRun: ...


@overload
def validate_run_policy(evidence: Evidence, plan: MeasurementConfig, *, release: bool = False) -> Never: ...


def validate_run_policy(
    evidence: Evidence, plan: MeasurementConfig | CompleteMeasurementPlan | SuiteMeasurementPlan, *, release: bool = False
) -> CompleteRun | SuiteRun | ScheduledRun:
    """Return the validated complete, suite or scheduled run for the supplied plan.

    A basic measurement declaration cannot establish run eligibility. Pass a
    complete or suite plan matching the evidence. With release=True, also
    enforce that plan's release requirements. A mismatch raises ValueError.
    """
    from research_repo_tools.suite_runs import validate_suite_policy

    if isinstance(plan, SuiteMeasurementPlan):
        if plan.schedule is not None:
            from research_repo_tools.scheduled_runs import validate_scheduled_policy

            return validate_scheduled_policy(evidence, plan, release=release)
        return validate_suite_policy(evidence, plan, release=release)
    if not isinstance(plan, CompleteMeasurementPlan):
        raise ValueError("run eligibility requires a complete measurement policy")
    run = validate_run_evidence(evidence)
    if not isinstance(run, CompleteRun):
        raise ValueError("suite evidence requires a suite measurement policy")
    return _validate_policy(evidence, plan, run, release=release)


def _validate_policy(evidence: Evidence, plan: CompleteMeasurementPlan, run: CompleteRun, *, release: bool = False) -> CompleteRun:
    if run.harness_mode != plan.harness_mode or run.schema != _RUN_SCHEMA_BY_PLAN[plan.schema]:
        raise ValueError("retained acquisition mode/schema differs from measurement policy")
    if release:
        from research_repo_tools.complete_runs import _ratio_incompatibilities

        reasons = _ratio_incompatibilities(evidence, run)
        if reasons:
            raise ValueError(f"release comparison is ineligible: {reasons}")
    if set(run.compatible) != set(plan.measurement.compatible):
        raise ValueError("retained compatibility fields differ from measurement policy")
    sources = dict(evidence.sources)
    pair = ReleasePair(dict(sources["current"].context)["release"], dict(sources["baseline"].context)["release"])
    if pair.current == pair.baseline and sources["current"].source_sha256 == sources["baseline"].source_sha256:
        raise ValueError("same-release comparisons require distinct source identities")
    if isinstance(plan.acquisition, _ExplicitAcquisition) and pair.current == pair.baseline and dict(sources["current"].context).get("mode") != "working-tree":
        raise ValueError("same-release acquisitions require a working-tree current source")
    if release and pair.current == pair.baseline:
        raise ValueError("same-release local comparisons cannot be promoted as release comparisons")
    policies = {}
    for phase, sample in run.phases:
        policies[phase] = _validate_phase_sample(plan, phase, sample, sources[phase])
    if run.series != _series(plan, policies):
        raise ValueError("retained series selections or phases differ from measurement policy")
    return run


def _validate_phase_sample(
    plan: CompleteMeasurementPlan, phase: str, sample: CompleteSample, source: Provenance, *, selection: tuple[str, ...] | None = None
) -> CompletePolicy:
    """Validate one available side without inventing an unavailable peer."""
    expected_policy = _phase_policy(plan, phase, source, selection=selection)
    if isinstance(plan.acquisition, _ExplicitAcquisition):
        context = dict(source.context)
        if any(tuple(name for name, _ in case.raw_files) != plan.raw_files for case in sample.cases):
            raise ValueError("retained raw files differ from acquisition declaration")
        if context.get("saved-sample") != (plan.saved_sample or "none"):
            raise ValueError("retained saved verification differs from acquisition declaration")
    if sample.policy != expected_policy:
        raise ValueError(f"{phase} sampling policy differs from measurement policy")
    for series in plan.series:
        if series.phase != phase:
            continue
        resolved = series.resolve(sample.policy.expected) if isinstance(series, DiscoveredSeries) else series
        if any(full_id not in sample.policy.expected for _, full_id in resolved.rows):
            raise ValueError(f"{phase} series refers to an unmeasured benchmark")
    return expected_policy


def _phase_policy(plan: CompleteMeasurementPlan, phase: str, source: Provenance, *, selection: tuple[str, ...] | None = None) -> CompletePolicy:
    """Resolve acquisition identity, commands and policy before accepting any phase output."""
    if phase not in ("baseline", "current"):
        raise ValueError("measurement phase must be baseline or current")
    selected = plan.baseline if phase == "baseline" else plan.current
    policy = selected.policy
    context = dict(source.context)
    if isinstance(plan.acquisition, _ExplicitAcquisition):
        _validate_phase_identity(source, plan, phase)
    if context.get("measurement-declaration") != _declaration(plan):
        raise ValueError(f"{phase} acquisition declaration differs from measurement policy or is missing")
    if isinstance(policy, DiscoveryPolicy):
        inventory = parse_inventory(context.get("discovery-inventory", "").encode("utf-8"))
        if set(dict(inventory.suites)) != {suite.name for suite in policy.discovery.suites} or inventory.excluded != policy.discovery.excluded:
            raise ValueError(f"{phase} discovery suites/exclusions differ from measurement policy")
        if not set(policy.discovery.required) <= set(inventory.expected):
            raise ValueError(f"{phase} retained discovery omits required IDs")
        expected_policy = policy.resolve(inventory.expected, selection=selection)
    else:
        expected_policy = policy
    for key, value in (("command", list(selected.command)), ("gate-command", list(selected.gate)), ("environment", dict(selected.environment))):
        if json.loads(context[key]) != value:
            raise ValueError(f"{phase} {key} differs from measurement policy")
    if any(context.get(key) != value for key, value in plan.measurement.context):
        raise ValueError(f"{phase} context differs from measurement policy")
    return expected_policy


def _prepare_phases(
    baseline: Path | None,
    current: Path,
    plan: CompleteMeasurementPlan,
    pair: ReleasePair | FirstRelease | SeriesBaseline,
    *,
    working_tree: bool = False,
    captured_sources: Mapping[str, CapturedSource] | None = None,
    verify: Callable[[], None] | None = None,
    active: tuple[str, ...] = ("baseline", "current"),
    progress: ProgressReporter | None = None,
    compilation: dict[str, tuple[str, ...]] | None = None,
    baseline_selection: tuple[str, ...] | None = None,
    checked_executables: dict[str, str] | None = None,
    on_sample: Callable[[str, CompleteSample, float], None] | None = None,
    phase_order: tuple[str, ...] = ("baseline", "current"),
    on_phase: Callable[[str, int, int], None] | None = None,
    on_phase_start: Callable[[str, int], None] | None = None,
    on_phase_sample: Callable[[str, CompleteSample, Provenance, int, int], None] | None = None,
    on_phase_failure: Callable[[str, int, Path, BaseException], None] | None = None,
) -> tuple[dict[str, CompletePolicy], dict[str, Provenance], Callable[[], tuple[tuple[tuple[str, CompleteSample], ...], tuple[tuple[str, Provenance], ...]]]]:
    """Prepare a complete unit; return the same validated sampler used by v1-v3."""
    reporter = ProgressReporter(mode="none") if progress is None else progress
    phases = {"baseline", "current"} if isinstance(pair, ReleasePair) else {"current"}
    if len(phase_order) != len(phases) or set(phase_order) != phases:
        raise ValueError("phase order must contain each selected source exactly once")
    for phase in active:
        plan.measurement.validate_release(getattr(pair, phase))
    roots = {
        phase: path.resolve(strict=True)
        for phase, path in (("baseline", baseline), ("current", current))
        if path is not None and (phase in active or (phase == "current" and plan.harness_mode == "common"))
    }
    if len(roots) == 2 and (
        roots["baseline"] == roots["current"]
        or any(left in right.parents for left, right in ((roots["baseline"], roots["current"]), (roots["current"], roots["baseline"])))
    ):
        raise ValueError("measurement checkouts must be distinct and nonoverlapping")
    checked_executables = checked_executables or {}
    compilation = compilation or {}
    if isinstance(plan.acquisition, _ExplicitAcquisition) and (plan.backend == "export") != (captured_sources is not None):
        raise ValueError("prepared sources must match the declared export/worktree backend")
    if captured_sources is not None:
        captured_sources = dict(captured_sources)
        if set(captured_sources) != phases:
            raise ValueError("captured sources must identify all selected phases")
        for phase, root in roots.items():
            receipt = captured_sources[phase]
            verify_export(receipt, root)
            receipt.verify()
    harness_root = roots["current"] if plan.harness_mode == "common" else roots[active[0]]
    roots = {phase: root for phase, root in roots.items() if phase in active}
    inventory = _inventory(harness_root, plan.harness)
    captured = {name: (_path(harness_root, name).read_bytes(), _path(harness_root, name).stat().st_mode & 0o777) for name in inventory}
    if any(path not in captured for _, path in plan.measurement.dependencies):
        raise ValueError("dependency resolution files must belong to the captured harness")
    originals = {}
    for phase, root in roots.items():
        names = _inventory(root, plan.phase_sources(phase))
        originals[phase] = (fingerprint_files(root, tuple(map(Path, names))), names)
        criterion = root / plan.measurement.criterion_dir
        if any(path.is_symlink() or path.is_junction() for path in (criterion, *criterion.parents) if path.is_relative_to(root)):
            raise ValueError("Criterion output contains a symlink or junction")
        # A complete run starts with no output tree, including partial scratch.
        if criterion.exists():
            raise ValueError("complete measurement requires an absent Criterion output tree")
    for root in roots.values() if plan.harness_mode == "common" else ():
        # Remove obsolete harness files matched by the same declared patterns.
        for pattern in plan.harness:
            for path in _glob_paths(root, pattern):
                name = path.relative_to(root).as_posix()
                _path(root, name)
                if name not in captured:
                    path.unlink()
        for name, (data, mode) in captured.items():
            path = _path(root, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(mode)
    effective = {}
    if isinstance(plan.acquisition, _ExplicitAcquisition):
        for phase, root in roots.items():
            names = set(_inventory(root, (*plan.phase_sources(phase), *plan.harness, *plan.measurement.workloads)))
            if captured_sources is not None:
                names.update(name for name, _, _ in captured_sources[phase].files if (root / name).exists())
            effective[phase] = _files(root, tuple(sorted(names)))
    before: dict[str, Provenance] = {}
    declared: dict[str, Provenance] = {}
    configurations = {}
    environments = {}
    inherited = {}
    executables: dict[str, tuple[Path, str]] = {}
    tools: dict[str, dict[str, tuple[Path, str]]] = {}
    for phase, root in roots.items():
        selected = plan.baseline if phase == "baseline" else plan.current
        config = replace(plan.measurement, command=selected.command, sources=plan.phase_sources(phase))
        configurations[phase] = config
        env = _overlay_environment(os.environ, selected.environment)
        inherited[phase] = env
        environments[phase] = private_environment(root, env, plan.measurement.criterion_dir) if checked_executables else env
        before[phase] = capture_provenance(
            root,
            config,
            getattr(pair, phase),
            mode="working-tree" if phase == "current" and working_tree else "tag",
            env=environments[phase],
            source=captured_sources[phase] if captured_sources is not None else None,
        )
        declared[phase] = replace(
            before[phase],
            context=tuple(
                {
                    **dict(before[phase].context),
                    "phase": phase,
                    "environment": json.dumps(dict(selected.environment), sort_keys=True),
                    "gate-command": json.dumps(selected.gate),
                    "original-source-sha256": originals[phase][0],
                    "original-source-inventory": json.dumps(originals[phase][1]),
                    "measurement-declaration": _declaration(plan),
                    **({"phase-source-case-sensitive": "false" if os.name == "nt" else "true"} if selected.sources is not None else {}),
                }.items()
            ),
        )
    require_match = plan.harness_mode == "common" and not (isinstance(pair, SeriesPair) and pair.history.policy == "compatible")
    early_fields = tuple(field for field in plan.measurement.compatible if field not in {"context.discovery-inventory", "context.sampling-policy"})
    compatibility = compare_provenance(declared[active[0]], declared[active[-1]], fields=early_fields)
    if require_match and not compatibility.compatible:
        raise ValueError(f"required benchmark provenance differs or is unknown before timing: {compatibility.differences}")

    def unchanged(phase: str) -> None:
        if verify is not None:
            verify()
        if captured_sources is not None:
            captured_sources[phase].verify()
        if effective and _files(roots[phase], tuple(name for name, _, _ in effective[phase])) != effective[phase]:
            raise ValueError(f"{phase} captured inputs changed")
        source = before[phase]
        if (
            capture_provenance(
                roots[phase],
                configurations[phase],
                getattr(pair, phase),
                mode=dict(source.context)["mode"],
                env=environments[phase],
                source=captured_sources[phase] if captured_sources is not None else None,
            )
            != source
        ):
            raise ValueError(f"{phase} measurement inputs or host/tool identity changed")
        if checked_executables and phase in executables:
            if executable_identity(roots[phase], checked_executables[phase], environments[phase]) != executables[phase]:
                raise ValueError(f"{phase} prepared executable changed before retention")

    def tool_identity(phase: str, program: str) -> tuple[Path, str]:
        path = resolve_executable(program, cwd=roots[phase], env=environments[phase])
        return path.resolve(strict=True), executable_digest(path)

    policies: dict[str, CompletePolicy] = {}
    for phase, root in roots.items():
        phase_plan = plan.baseline if phase == "baseline" else plan.current
        gate_program = phase_plan.gate[0]
        if compilation and phase in compilation:
            command = compilation[phase]
            if checked_executables:
                artifact = checked_executables[phase]
                if _path(root, artifact).exists():
                    raise ValueError(f"{phase} compiled executable must be absent before compilation: {artifact}")
                programs = {command[0], *(probe[0] for _, probe in plan.measurement.probes)} - {artifact}
                tools[phase] = {program: tool_identity(phase, program) for program in sorted(programs)}
                if gate_program != artifact and gate_program not in tools[phase]:
                    try:
                        tools[phase][gate_program] = tool_identity(phase, gate_program)
                    except ExecutableNotFoundError:
                        # Compilation may supply a gate at an explicit path in this export.
                        if not os.path.dirname(gate_program) or not (root / gate_program).resolve().is_relative_to(root):
                            raise
            with reporter.stage("compilation", suite=reporter.suite, phase=phase):
                run_command_live(command[0], command[1:], cwd=root, env=environments[phase], timeout=plan.measurement.timeout)
            if checked_executables:
                artifact = checked_executables[phase]
                executables[phase] = executable_identity(root, artifact, environments[phase])
                if gate_program != artifact and gate_program not in tools[phase]:
                    gate_tool = tool_identity(phase, gate_program)
                    if not gate_tool[0].is_relative_to(root):
                        raise ValueError(f"{phase} generated gate executable is outside the phase export")
                    tools[phase][gate_program] = gate_tool
            unchanged(phase)
            if (root / plan.measurement.criterion_dir).exists():
                raise ValueError("compilation produced timing output before measurement")
        policy = phase_plan.policy
        if isinstance(policy, DiscoveryPolicy):
            with reporter.stage("discovery", suite=reporter.suite, phase=phase):
                inventory = discover_inventory(root, policy.discovery, env=environments[phase])
            # Keep the native inventory intact for replay. Only the matched
            # historical IDs belong in the measurement and sampling policy.
            policies[phase] = policy.resolve(inventory.expected, selection=baseline_selection if phase == "baseline" else None)
            rows = {full_id for series in plan.series if isinstance(series, RunSeries) and series.phase == phase for _, full_id in series.rows}
            if not rows <= set(policies[phase].expected):
                raise ValueError(f"{phase} discovered inventory omits series IDs: {sorted(rows - set(policies[phase].expected))}")
            source = declared[phase]
            declared[phase] = replace(
                source, context=(*source.context, ("discovery-inventory", json.dumps(json.loads(serialize_inventory(inventory)), sort_keys=True)))
            )
        else:
            policies[phase] = policy
        if plan.schema >= 3:
            source = declared[phase]
            declared[phase] = replace(source, context=(*source.context, ("sampling-policy", serialize_policy(policies[phase]).decode("utf-8"))))
        for selected in roots:
            unchanged(selected)
            if (roots[selected] / plan.measurement.criterion_dir).exists():
                raise ValueError("discovery produced timing output before measurement")

    compatibility = compare_provenance(declared[active[0]], declared[active[-1]], fields=plan.measurement.compatible)
    if require_match and not compatibility.compatible:
        raise ValueError(f"required benchmark provenance differs or is unknown before timing: {compatibility.differences}")
    _series(plan, policies)
    if (
        isinstance(pair, ReleasePair)
        and len(active) == 2
        and pair.current == pair.baseline
        and before["baseline"].source_sha256 == before["current"].source_sha256
    ):
        raise ValueError("same-release comparisons require distinct source identities")

    for phase, root in roots.items():
        gate = getattr(plan, phase).gate
        with reporter.stage("gate", suite=reporter.suite, phase=phase):
            if checked_executables and (gate_tool := tools[phase].get(gate[0])) is not None and tool_identity(phase, gate[0]) != gate_tool:
                raise ValueError(f"{phase} gate executable changed before preflight")
            result = run_command_live(gate[0], gate[1:], cwd=root, env=environments[phase], timeout=plan.measurement.timeout, check=False)
            # A gate finishes only after its command and evidence checks pass.
            if result.returncode:
                raise ValueError(f"{phase} preflight gate failed")
            for checked in roots:
                unchanged(checked)
            if any((directory / plan.measurement.criterion_dir).exists() for directory in roots.values()):
                raise ValueError("preflight gate produced timing output before measurement")

    in_progress: tuple[str, int] | None = None

    def check_saved_sample(phase: str, criterion: Path) -> None:
        if isinstance(names := plan.sample_names, FreshAndSaved):
            from research_repo_tools.criterion_baselines import validate_saved_sample

            validate_saved_sample(
                criterion,
                names.saved,
                policies[phase],
                fresh_sample=names.fresh,
                raw_files=("benchmark.json", "estimates.json", "sample.json", *plan.raw_files),
            )

    def collect() -> tuple[tuple[tuple[str, CompleteSample], ...], tuple[tuple[str, Provenance], ...]]:
        nonlocal in_progress
        samples: list[tuple[str, CompleteSample]] = []
        sources: list[tuple[str, Provenance]] = []
        for phase in phase_order:
            if phase not in roots:
                continue
            root = roots[phase]
            selected = plan.baseline if phase == "baseline" else plan.current
            unchanged(phase)
            if (root / plan.measurement.criterion_dir).exists():
                raise ValueError(f"{phase} timing output appeared before its measurement")
            started = time.monotonic()
            started_ns = time.time_ns()
            if on_phase_start is not None:
                on_phase_start(phase, started_ns)
            in_progress = phase, started_ns
            with reporter.stage("acquisition", suite=reporter.suite, phase=phase):
                program: str | Path = selected.command[0]
                if checked_executables:
                    private_environment(root, inherited[phase], plan.measurement.criterion_dir)
                    if any(tool_identity(phase, name) != previous for name, previous in tools[phase].items()):
                        raise ValueError(f"{phase} prepared tool executable changed before measurement")
                    program, digest = executable_identity(root, checked_executables[phase], environments[phase])
                    if (program, digest) != executables[phase]:
                        raise ValueError(f"{phase} prepared executable changed before measurement")
                result = run_command_live(program, selected.command[1:], cwd=root, env=environments[phase], timeout=plan.measurement.timeout)
            finished_ns = time.time_ns()
            if result.returncode:
                raise ValueError(f"{phase} measurement failed")
            criterion = root / plan.measurement.criterion_dir
            check_saved_sample(phase, criterion)
            samples.append((phase, collect_complete_sample(criterion, plan.sample_names.fresh, policies[phase], raw_files=plan.raw_files)))
            unchanged(phase)
            source = declared[phase]
            context = {
                **dict(source.context),
                "gate-status": "passed",
                **({"saved-sample": plan.saved_sample or "none"} if isinstance(plan.acquisition, _ExplicitAcquisition) else {}),
            }
            sources.append((phase, Provenance(source.revision, source.source_sha256, source.harness_sha256, tuple(context.items()))))
            in_progress = None
            if on_phase_sample is not None:
                on_phase_sample(phase, samples[-1][1], sources[-1][1], started_ns, finished_ns)
            if on_phase is not None:
                on_phase(phase, started_ns, finished_ns)
            if on_sample is not None:
                on_sample(phase, samples[-1][1], time.monotonic() - started)
        for phase, root in roots.items():
            unchanged(phase)
            criterion = root / plan.measurement.criterion_dir
            retained_sample = dict(samples)[phase]
            if collect_complete_sample(criterion, plan.sample_names.fresh, policies[phase], raw_files=plan.raw_files) != retained_sample:
                raise ValueError(f"{phase} raw observations changed before retention")
            check_saved_sample(phase, criterion)
        return tuple(samples), tuple(sources)

    def acquire() -> tuple[tuple[tuple[str, CompleteSample], ...], tuple[tuple[str, Provenance], ...]]:
        try:
            return collect()
        except BaseException as error:
            if in_progress is not None and on_phase_failure is not None:
                phase, started = in_progress
                try:
                    on_phase_failure(phase, started, roots[phase] / plan.measurement.criterion_dir, error)
                except BaseException as retention_error:
                    raise BaseExceptionGroup("measurement and interrupted-output retention failed", [error, retention_error]) from None
            raise

    return policies, declared, acquire


def measure_prepared_pair(
    baseline: Path,
    current: Path,
    plan: CompleteMeasurementPlan,
    pair: ReleasePair,
    *,
    working_tree: bool = False,
    captured_sources: Mapping[str, CapturedSource] | None = None,
    verify: Callable[[], None] | None = None,
    progress: ProgressReporter | None = None,
) -> Evidence:
    """Measure two disposable, caller-owned checkouts using captured current files.

    Commands are trusted consumer code. Both gates pass independently before any
    timing. Retained raw files survive checkout cleanup. No Git state is mutated by
    this function; measure_pair owns optional worktree lifecycle.
    """
    reporter = ProgressReporter(mode="none") if progress is None else progress

    def accepted_sample(phase: str, sample: CompleteSample, elapsed: float) -> None:
        reporter.accept(phase, len(sample.cases), elapsed)

    policies, _declared, acquire = _prepare_phases(
        baseline, current, plan, pair, working_tree=working_tree, captured_sources=captured_sources, verify=verify, progress=reporter, on_sample=accepted_sample
    )
    # Historical plans retain separate work classes: they do not declare the
    # suite-level contract needed to extrapolate timing between phases.
    reporter.budget({phase: len(policy.expected) for phase, policy in policies.items()})
    samples, sources = acquire()
    series = _series(plan, policies)

    run = CompleteRun(
        tuple(samples),
        series,
        plan.measurement.compatible,
        schema=_RUN_SCHEMA_BY_PLAN[plan.schema],
        harness_mode=plan.harness_mode,
    )
    retained = Evidence(serialize_run(run), run.schema, tuple(sources))
    validate_run_policy(retained, plan)
    return retained


def _plan_document(plan: CompleteMeasurementPlan) -> dict[str, Any]:
    """Serialize the measurement declaration with its phase-specific workload policies and report series."""
    acquisition = plan.acquisition
    if not isinstance(acquisition, _ExplicitAcquisition):
        raise ValueError("explicit acquisition declaration requires measurement schema 4")
    config = plan.measurement
    document: dict[str, Any] = {
        "schema": 4,
        "harness-mode": acquisition.harness_mode,
        "backend": acquisition.backend,
        "sources": config.sources,
        "harness": config.harness,
        "workloads": acquisition.workloads,
        "raw-files": acquisition.raw_files,
        "criterion-dir": config.criterion_dir,
        "sample": config.sample,
        "timeout": config.timeout,
        "probes": dict(config.probes),
        "dependencies": dict(config.dependencies),
        **({"dependency-records": dict(config.dependency_records)} if config.dependency_records else {}),
        "context": dict(config.context),
        "compatible": tuple(sorted(config.compatible)),
        "statistics": plan.baseline.policy.statistics,
        "confidence-level": plan.baseline.policy.confidence_level,
        "unit": plan.baseline.policy.unit,
        "phases": {},
        "series": [],
    }
    if config.minimum_release is not None:
        document["minimum-release"] = config.minimum_release
    if acquisition.saved_sample is not None:
        document["saved-sample"] = acquisition.saved_sample
    for phase in ("baseline", "current"):
        selected = getattr(plan, phase)
        policy = selected.policy
        entry: dict[str, Any] = {"command": selected.command, "gate": selected.gate, "environment": dict(selected.environment)}
        if selected.sources is not None:
            entry["sources"] = selected.sources
        if isinstance(policy.sampling, PerCaseCounts):
            entry["sample-counts"] = dict(policy.sampling.assignments)
        else:
            entry["sample-count"] = policy.sampling.count
        if isinstance(policy, CompletePolicy):
            entry["expected"] = policy.expected
        else:
            entry["discovery"] = {
                "required": policy.discovery.required,
                "excluded": policy.discovery.excluded,
                "suites": [
                    {"name": suite.name, "command": suite.command, "cwd": suite.cwd, "environment": dict(suite.environment), "timeout": suite.timeout}
                    for suite in policy.discovery.suites
                ],
            }
        document["phases"][phase] = entry
    for series in plan.series:
        entry = {"name": series.name, "phase": series.phase}
        if isinstance(series, RunSeries):
            entry["rows"] = dict(series.rows)
        else:
            entry["select"] = {"include": series.include, "exclude": series.exclude}
        document["series"].append(entry)
    return document


def validate_acquisition(evidence: Evidence, run: CompleteRun) -> None:
    """Validate v3 self-description; independent release policy is still required."""
    sources = dict(evidence.sources)
    declarations = [dict(sources[phase].context).get("measurement-declaration") for phase in ("baseline", "current")]
    if declarations[0] is None or declarations[0] != declarations[1]:
        raise ValueError("complete acquisition requires matching phase declarations")
    plan = parse_plan(_object(_load_json(declarations[0].encode("utf-8"), "acquisition declaration"), "acquisition declaration"))
    if not isinstance(plan.acquisition, _ExplicitAcquisition):
        raise ValueError("v3 evidence requires a schema-4 acquisition declaration")
    _validate_policy(evidence, plan, run)


def _validate_phase_identity(source: Provenance, plan: CompleteMeasurementPlan, phase: str) -> None:
    """Required per-phase identity is acquisition proof, not cross-phase equality."""
    from research_repo_tools.host_metadata import parse_host
    from research_repo_tools.source_exports import _names, parse_source_record

    context = dict(source.context)
    if source.harness_sha256 is None:
        raise ValueError(f"{phase} acquisition is missing its harness identity")
    if context.get("mode") not in {"tag", "working-tree"} or (phase == "baseline" and context.get("mode") != "tag"):
        raise ValueError("invalid acquisition source mode/phase")
    if plan.backend == "worktree" and "source-export" in context:
        raise ValueError("worktree declaration cannot qualify exported source evidence")
    host = parse_host(context["host"].encode("utf-8"))
    declared_tools = {name for name, _ in plan.measurement.probes}
    recorded_tools = {name.removeprefix("tool.") for name in context if name.startswith("tool.")}
    if recorded_tools != declared_tools or set(dict(host.tools)) != declared_tools:
        raise ValueError(f"{phase} acquisition tool inventory differs from declaration")
    for name, observed in host.tools:
        if observed is None or json.loads(context["tool." + name]) != observed:
            raise ValueError(f"{phase} acquisition tool observation is missing or inconsistent")
    records = dict(plan.measurement.dependency_records)
    if {name.removeprefix("dependency-record.") for name in context if name.startswith("dependency-record.")} != records.keys():
        raise ValueError(f"{phase} acquisition package records differ from declaration")
    for name in records:
        _digest(context["dependency-record." + name], f"{name} package record")
    declared_dependencies = {name for name, _ in plan.measurement.dependencies} | records.keys()
    if {name.removeprefix("dependency.") for name in context if name.startswith("dependency.")} != declared_dependencies:
        raise ValueError(f"{phase} acquisition dependency inventory differs from declaration")
    for name in declared_dependencies:
        _string(context["dependency." + name], "dependency observation")
    inventories = {}
    for key in ("source-inventory", "harness-inventory", "original-source-inventory"):
        names = _strings(json.loads(context[key]), key)
        _names(None, names)
        inventories[key] = names
    if getattr(plan, phase).sources is not None:
        patterns = plan.phase_sources(phase)
        case = context.get("phase-source-case-sensitive")
        if case not in {"true", "false"}:
            raise ValueError("phase source selection requires its captured native case semantics")
        for key in ("source-inventory", "original-source-inventory"):
            if any(not any(PurePosixPath(name).full_match(pattern, case_sensitive=case == "true") for pattern in patterns) for name in inventories[key]):
                raise ValueError("retained source inventory differs from phase source selection")
    elif "phase-source-case-sensitive" in context:
        raise ValueError("phase case receipt requires an explicit phase source selection")
    modes = _array(json.loads(context.get("harness-modes", "null")), "harness modes")
    if any(not isinstance(item, list) or len(item) != 2 or type(item[1]) is not int or not 0 <= item[1] <= 0o777 for item in modes):
        raise ValueError("invalid captured harness modes")
    if tuple(item[0] for item in modes) != inventories["harness-inventory"]:
        raise ValueError("captured harness mode inventory differs")
    if plan.measurement.workloads:
        _digest(context.get("workload-sha256"), "workload identity")
        _names(None, _strings(json.loads(context.get("workload-inventory", "null")), "workload inventory"))
    elif {"workload-sha256", "workload-inventory"} & context.keys():
        raise ValueError("workload identity requires declared workload files")
    if plan.harness_mode == "independent" and (
        source.source_sha256 != context["original-source-sha256"] or inventories["source-inventory"] != inventories["original-source-inventory"]
    ):
        raise ValueError("independent acquisition must retain its original source identity")
    if plan.backend == "export":
        if "source-export" not in context:
            raise ValueError("export acquisition requires captured source provenance")
        receipt = parse_source_record(context["source-export"], source.revision)
        if receipt.mode != ("working-tree" if context["mode"] == "working-tree" else "revision"):
            raise ValueError("export source mode differs from acquisition")
        names = {name for name, _, _ in receipt.files}
        if getattr(plan, phase).sources is not None:
            expected = {
                name
                for name in names
                if any(
                    PurePosixPath(name).full_match(pattern, case_sensitive=context["phase-source-case-sensitive"] == "true")
                    for pattern in plan.phase_sources(phase)
                )
            }
            if expected != set(inventories["original-source-inventory"]):
                raise ValueError("original source inventory differs from phase source selection")
        required = set(inventories["original-source-inventory"])
        required.update(records.values())
        if plan.harness_mode == "independent":
            required.update(inventories["harness-inventory"])
        if not required <= names:
            raise ValueError("acquisition inputs are absent from the captured source")
