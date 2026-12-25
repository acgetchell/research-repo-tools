"""Complete suite evidence with explicit absence and observation-level ratios."""

import json
import re
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, assert_never

from research_repo_tools.benchmark_series import SeriesHistory
from research_repo_tools.common_measurement import CompleteMeasurementPlan, DiscoveredSeries, _phase_policy, _validate_phase_sample
from research_repo_tools.complete_runs import (
    RUN_SCHEMA_V4,
    RUN_SCHEMA_V6,
    RUN_SCHEMA_V7,
    CompleteCase,
    CompleteSample,
    _integer,
    _parse_complete_sample,
    _validate_phase_source,
    _validate_sample_source,
    parse_policy,
)
from research_repo_tools.criterion import Comparison, Statistic, Unit, _format_estimate, _markdown_text
from research_repo_tools.evidence import Evidence, Provenance, _load_json, _object, _string, compare_provenance, deterministic_json, fingerprint_files
from research_repo_tools.host_metadata import parse_host
from research_repo_tools.publication import GlobCheck, _inventory, _inventory_case_sensitive, _path
from research_repo_tools.release_pairs import FirstRelease, ReleasePair
from research_repo_tools.source_exports import _parse_source_document, parse_source_record
from research_repo_tools.suite_measurement import AcquisitionSuite, SuiteMeasurementPlan, _comparison_fields, parse_suite_plan

__all__ = ["FIRST_RELEASE_RUN_SCHEMA", "SUITE_RUN_SCHEMA", "SuiteRun", "SuiteRunMode", "comparison_incompatibilities", "parse_suite_run"]

FIRST_RELEASE_RUN_SCHEMA = RUN_SCHEMA_V6
SUITE_RUN_SCHEMA = RUN_SCHEMA_V4


def _source(value: object) -> Provenance:
    raw = _object(value, "unit provenance", {"revision", "source_sha256", "harness_sha256", "context"})
    return Provenance(
        _string(raw["revision"], "revision"),
        _string(raw["source_sha256"], "source digest"),
        _string(raw["harness_sha256"], "harness digest"),
        tuple((key, _string(value, key)) for key, value in _object(raw["context"], "source context").items()),
    )


@dataclass(frozen=True, slots=True)
class _PreparedSource:
    plan: CompleteMeasurementPlan
    phase: str
    source: Provenance
    selection: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        context = dict(self.source.context)
        if {"gate-status", "saved-sample"} & context.keys():
            raise ValueError("prepared phase cannot claim completed sample results")
        _validate_phase_source(self.source, self.phase)
        policy = _phase_policy(self.plan, self.phase, self.source, selection=self.selection)
        if parse_policy(context.get("sampling-policy", "").encode("utf-8")) != policy:
            raise ValueError("prepared sampling policy differs from declaration")


@dataclass(frozen=True, slots=True)
class _CompletedSource:
    plan: CompleteMeasurementPlan
    phase: str
    source: Provenance
    sample: CompleteSample
    selection: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        _validate_sample_source(self.source, self.phase)
        _validate_phase_sample(self.plan, self.phase, self.sample, self.source, selection=self.selection)
        if parse_policy(dict(self.source.context).get("sampling-policy", "").encode("utf-8")) != self.sample.policy:
            raise ValueError("unit retained sampling policy differs from its complete sample")

    def matches_preparation(self, expected: Provenance) -> bool:
        context = tuple((key, value) for key, value in self.source.context if key not in {"gate-status", "saved-sample"})
        return replace(self.source, context=context) == expected


def validate_unit(
    value: object,
    suite: AcquisitionSuite,
    decisions: dict[str, Any],
    prepared: dict[str, Provenance] | None = None,
    *,
    baseline_selection: tuple[str, ...] | None = None,
) -> tuple[tuple[str, CompleteSample, Provenance], ...]:
    """Validate a whole paired unit; unavailable sides have no sample object."""
    unit = _object(value, "acquisition unit", {"name", "contract", "availability", "session", "started_ns", "finished_ns", "observations"})
    if unit["name"] != suite.name or unit["contract"] != suite.contract or deterministic_json(unit["availability"]) != deterministic_json(decisions):
        raise ValueError("unit declaration or availability differs")
    if not isinstance(unit["session"], str) or re.fullmatch(r"[0-9a-f]{32}", unit["session"]) is None:
        raise ValueError("unit requires a collection session identity")
    started, finished = (_integer(unit[key], key) for key in ("started_ns", "finished_ns"))
    if started < 0 or finished < started:
        raise ValueError("unit collection interval is invalid")
    observations = _object(unit["observations"], "unit observations")
    active = [phase for phase, decision in decisions.items() if decision["state"] == "available"]
    if observations.keys() != set(active):
        raise ValueError("unit must contain exactly its available sides")
    parsed = []
    for phase in active:
        observation = _object(observations[phase], "unit observation", {"sample", "source"})
        sample = _parse_complete_sample(observation["sample"])
        source = _source(observation["source"])
        context = dict(source.context)
        completed = _CompletedSource(suite.measurement, phase, source, sample, baseline_selection if phase == "baseline" else None)
        if context.get("release") != decisions[phase]["release"] or context.get("source-export") is None:
            raise ValueError("unit source differs from independently resolved availability")
        record = parse_source_record(context["source-export"], source.revision)
        if record.document() != decisions[phase]["source"]:
            raise ValueError("unit source differs from independently resolved availability")
        if prepared is not None and (phase not in prepared or not completed.matches_preparation(prepared[phase])):
            raise ValueError(f"{suite.name}/{phase} checkpoint observations differ from current independently prepared inputs")
        parsed.append((phase, sample, source))
    if len(parsed) == 2 and suite.measurement.harness_mode == "common" and decisions["baseline"].get("history-policy") != "compatible":
        compatible = compare_provenance(parsed[0][2], parsed[1][2], fields=suite.measurement.measurement.compatible)
        if not compatible.compatible:
            raise ValueError(f"common suite provenance differs: {compatible.differences}")
    return tuple(parsed)


@dataclass(frozen=True, slots=True)
class PhasePolicyView:
    """Derived inventory view, including an absent phase; never a CompletePolicy."""

    expected: tuple[str, ...]
    statistics: tuple[Statistic, ...]
    confidence_level: float
    unit: Unit
    sample_counts: tuple[tuple[str, int], ...]


@dataclass(frozen=True, slots=True)
class PhaseView:
    """The cases and reporting policy visible for one phase of a suite run."""

    policy: PhasePolicyView
    cases: tuple[CompleteCase, ...]


@dataclass(frozen=True, slots=True)
class SeriesView:
    """A named phase-specific mapping of report rows to workloads."""

    name: str
    phase: str
    rows: tuple[tuple[str, str], ...]


class SuiteRunMode(StrEnum):
    """The phase layout of a retained run. Series history records why a baseline phase is absent."""

    PAIRED = SUITE_RUN_SCHEMA
    FIRST_RELEASE = FIRST_RELEASE_RUN_SCHEMA
    SERIES_BASELINE = RUN_SCHEMA_V7

    @property
    def _phases(self) -> tuple[str, ...]:
        """Include declared phases even if all their workloads were unavailable."""
        match self:
            case SuiteRunMode.PAIRED:
                return ("baseline", "current")
            case SuiteRunMode.FIRST_RELEASE | SuiteRunMode.SERIES_BASELINE:
                return ("current",)
            case _:
                assert_never(self)


type _Units = tuple[dict[str, Any], ...]
type _Observations = tuple[tuple[str, str, CompleteSample, Provenance], ...]
type _Sources = tuple[tuple[str, Provenance], ...]


def _unit_inputs(
    plan: SuiteMeasurementPlan, unit: dict[str, Any], phases: tuple[str, ...], envelope: _Sources | None
) -> tuple[dict[str, tuple[str, str]], SeriesHistory | None]:
    """Bind every suite to the same release labels and source receipts, including absent sides."""
    sources = dict(envelope or ())
    first = "baseline" not in phases
    if envelope is not None and set(sources) != set(phases):
        raise ValueError("suite run source assertions differ from its release mode")
    availability = _object(unit.get("availability"), "unit availability for release mode", set(phases))
    releases: dict[str, str] = {}
    receipts: dict[str, str] = {}
    records = {}
    for phase in phases:
        if envelope is None:
            # The public constructor also accepts standalone units without an evidence envelope.
            decision = _object(availability[phase], "availability decision")
            releases[phase] = _string(decision.get("release"), "suite release")
            raw = _object(decision.get("source"), "availability source")
            record = _parse_source_document(raw, _string(raw.get("revision"), "revision"))
            receipts[phase] = deterministic_json(record.document()).decode("utf-8")
        else:
            source = sources[phase]
            context = dict(source.context)
            releases[phase] = context.get("release", "")
            receipts[phase] = context.get("source-export", "")
            record = parse_source_record(receipts[phase], source.revision)
            if context.get("mode") != ("working-tree" if record.mode == "working-tree" else "tag"):
                raise ValueError("suite envelope source mode differs from its receipt")
            if record.sha256 != source.source_sha256:
                raise ValueError("suite envelope source identity differs")
        records[phase] = record
    selection = FirstRelease(releases["current"]) if first else ReleasePair(releases["current"], releases["baseline"])
    current = records["current"]
    if isinstance(selection, ReleasePair):
        if selection.current == selection.baseline and (current.sha256 == records["baseline"].sha256 or current.mode != "working-tree"):
            raise ValueError("same-release suite runs require a distinct working-tree source")
        if records["baseline"].mode != "revision":
            raise ValueError("baseline requires a revision source")
    elif selection.current != releases["current"] or current.mode != "working-tree":
        raise ValueError("first-release evidence requires a canonical release and working-tree source")
    history = None
    if plan.benchmark_series is not None and envelope is not None:
        selections = {dict(source.context).get("benchmark-series-selection") for source in sources.values()}
        if len(selections) != 1 or (recorded := selections.pop()) is None:
            raise ValueError("every phase must record the same benchmark series selection")
        history = SeriesHistory.parse(_load_json(recorded.encode(), "series selection"))
        history.selection(plan, releases["current"])
        if history.current_only != first or (not first and history.predecessor != (releases["baseline"], sources["baseline"].revision)):
            raise ValueError("retained series predecessor differs")
    elif plan.history_policy != "paired":
        raise ValueError("optional history requires the frozen release selection")
    return {phase: (releases[phase], receipts[phase]) for phase in phases}, history


def _parse_units(plan: SuiteMeasurementPlan, units: _Units, mode: SuiteRunMode, sources: _Sources | None) -> tuple[_Observations, SeriesHistory | None]:
    """Validate each unit once and retain observations in suite and phase order."""
    if plan.schedule is not None:
        raise ValueError("scheduled declarations require complete-run v5 receipts")
    if mode is not SuiteRunMode.PAIRED and (mode is SuiteRunMode.SERIES_BASELINE) != (plan.benchmark_series is not None):
        raise ValueError("current-only evidence differs from declared series mode")
    if [item.get("name") for item in units] != [item.name for item in plan.suites]:
        raise ValueError("suite unit inventory/order differs from declaration")
    phases = mode._phases
    inputs, history = _unit_inputs(plan, units[0], phases, sources)
    expected: dict[tuple[str, str], tuple[str, ...]] = {}
    observations = []
    owners: set[tuple[str, str]] = set()
    for suite, unit in zip(plan.suites, units, strict=True):
        decisions = {phase: plan.decision(suite, phase, *inputs[phase], history) for phase in phases}
        if plan.benchmark_series is not None:
            for phase in phases:
                if phase == "baseline" and plan.history_policy == "compatible" and decisions[phase]["state"] == "unavailable":
                    continue
                expected[suite.name, phase] = plan.required(suite.name, phase, history)
        selection = plan.baseline_selection(suite.name, history) if (suite.name, "baseline") in expected else None
        for phase, sample, source in validate_unit(unit, suite, decisions, baseline_selection=selection):
            for full_id in sample.policy.expected:
                owner = (phase, full_id)
                if owner in owners:
                    raise ValueError("duplicate benchmark ownership across units")
                owners.add(owner)
            observations.append((suite.name, phase, sample, source))
    if mode is not SuiteRunMode.PAIRED and not observations:
        raise ValueError("first-release evidence requires at least one complete suite observation")
    if plan.benchmark_series is not None and {(name, side): sample.policy.expected for name, side, sample, _ in observations} != expected:
        raise ValueError("retained series workload inventory differs")
    return tuple(observations), history


@dataclass(frozen=True, slots=True, init=False)
class SuiteRun:
    """Immutable authoritative units with phase views derived from the validated run."""

    plan: SuiteMeasurementPlan
    mode: SuiteRunMode
    _documents: tuple[bytes, ...] = field(repr=False)
    _sources: _Sources | None = field(repr=False, compare=False)
    _observations: _Observations = field(init=False, repr=False)
    history: SeriesHistory | None = field(init=False, repr=False)

    def __init__(
        self,
        plan: SuiteMeasurementPlan,
        units: _Units | None = None,
        observations: _Observations | None = None,
        *,
        mode: SuiteRunMode = SuiteRunMode.PAIRED,
        _documents: tuple[bytes, ...] = (),
        _sources: _Sources | None = None,
    ) -> None:
        # dataclasses.replace passes the immutable snapshots back through this constructor.
        mode = SuiteRunMode(mode)
        if units is None:
            units = tuple(_object(_load_json(data, "unit"), "unit") for data in _documents)
        else:
            units = tuple(_object(unit, "unit") for unit in units)
        sources = None if _sources is None else tuple((phase, source) for phase, source in _sources)
        parsed, history = _parse_units(plan, units, mode, sources)
        object.__setattr__(self, "history", history)
        object.__setattr__(self, "_sources", sources)
        object.__setattr__(self, "plan", plan)
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "_documents", tuple(deterministic_json(unit) for unit in units))
        object.__setattr__(self, "_observations", parsed)
        if observations is not None and tuple(observations) != parsed:
            raise ValueError("suite observations differ from authoritative units")

    @property
    def units(self) -> _Units:
        """Return detached JSON documents for transport and checkpoint comparisons."""
        return tuple(json.loads(data) for data in self._documents)

    @property
    def observations(self) -> _Observations:
        """List only measured sides, in declared suite order."""
        return self._observations

    @property
    def first_release(self) -> bool:
        """Return whether this run captured the project's first stable release."""
        return self.mode is SuiteRunMode.FIRST_RELEASE

    @property
    def series_baseline(self) -> bool:
        """Return whether this run established the initial baseline for a declared benchmark series."""
        return self.mode is SuiteRunMode.SERIES_BASELINE and not self.comparison_skipped

    @property
    def comparison_skipped(self) -> bool:
        """Whether a published predecessor existed and the policy omitted its measurement."""
        return self.current_only and self.history is not None and self.history.predecessor is not None

    @property
    def current_only(self) -> bool:
        """Return whether the acquisition has no baseline phase."""
        return self.mode is not SuiteRunMode.PAIRED

    @property
    def schema(self) -> str:
        """Return the retained evidence schema for the run's release mode."""
        return self.mode.value

    @property
    def harness_mode(self) -> str:
        """Return the harness mode declared in the retained acquisition plan."""
        return self.plan.harness_mode

    @property
    def phases(self) -> tuple[tuple[str, PhaseView], ...]:
        """Build baseline and current views for paired runs, or just the current view for first releases and series baselines."""
        settings = self.plan.suites[0].measurement.baseline.policy
        result = []
        for phase in self.mode._phases:
            measured = (case for _, side, sample, _ in self.observations if side == phase for case in sample.cases)
            cases = tuple(sorted(measured, key=lambda case: case.full_id))
            counts = tuple((case.full_id, case.sample_count) for case in cases)
            policy = PhasePolicyView(tuple(name for name, _ in counts), settings.statistics, settings.confidence_level, settings.unit, counts)
            result.append((phase, PhaseView(policy, cases)))
        return tuple(result)

    @property
    def series(self) -> tuple[SeriesView, ...]:
        """Build series views in suite order from the available phase samples."""
        samples = {(suite, phase): sample for suite, phase, sample, _ in self.observations}
        result = []
        for suite in self.plan.suites:
            for series in suite.measurement.series:
                if self.current_only and series.phase != "current":
                    continue
                sample = samples.get((suite.name, series.phase))
                rows = () if sample is None else series.resolve(sample.policy.expected).rows if isinstance(series, DiscoveredSeries) else series.rows
                result.append(SeriesView(f"{suite.name}/{series.name}", series.phase, rows))
        return tuple(result)

    def observation(self, phase: str, full_id: str) -> tuple[str, CompleteSample, Provenance]:
        """Find the unique retained observation for a phase and workload or reject ambiguity or absence."""
        for suite, side, sample, source in self.observations:
            if side == phase and full_id in sample.policy.expected:
                return suite, sample, source
        raise ValueError(f"observation is unavailable or ambiguous: {phase}/{full_id}")


@dataclass(frozen=True, slots=True)
class _ParsedSuite:
    """Keep the original JSON local to validation and rendering, outside the public run."""

    evidence: Evidence
    run: SuiteRun
    units: _Units
    reused: tuple[str, ...]


def _parse_suite(evidence: Evidence, *, declaration: bytes | None = None) -> _ParsedSuite:
    try:
        mode = SuiteRunMode(evidence.payload_schema)
    except ValueError as error:
        raise ValueError("requires suite-run evidence") from error
    raw = _object(_load_json(evidence.payload, "suite run"), "suite run", {"schema", "declaration", "units", "reused"})
    if raw["schema"] != evidence.payload_schema or not isinstance(raw["units"], list):
        raise ValueError("invalid suite run schema/units")
    plan = parse_suite_plan(_object(raw["declaration"], "suite declaration"))
    units = tuple(raw["units"])
    reused = raw["reused"]
    if (
        not isinstance(reused, list)
        or any(not isinstance(name, str) for name in reused)
        or len(set(reused)) != len(reused)
        or not set(reused) <= {suite.name for suite in plan.suites}
    ):
        raise ValueError("retained unit attribution must name unique declared units")
    run = SuiteRun(plan, units, mode=mode, _sources=evidence.sources)
    if declaration is not None and deterministic_json(plan.document()) != declaration:
        raise ValueError("suite acquisition declaration changed")
    return _ParsedSuite(evidence, run, units, tuple(reused))


def parse_suite_run(evidence: Evidence) -> SuiteRun:
    """Validate suite-run evidence against the declared units and release mode."""
    return _parse_suite(evidence).run


def comparison_incompatibilities(evidence: Evidence, numerator: tuple[str, str], denominator: tuple[str, str]) -> tuple[str, ...]:
    """Explain eligibility for (phase, native full ID) observations, including peers."""
    return comparison_for_run(parse_suite_run(evidence), numerator, denominator)


def comparison_for_run(run: SuiteRun, numerator: tuple[str, str], denominator: tuple[str, str]) -> tuple[str, ...]:
    """Return the reasons two observations cannot support a paired comparison.

    An empty result means the observations satisfy the comparison policy.
    """
    a, left, first = run.observation(*numerator)
    b, right, second = run.observation(*denominator)
    if run.comparison_skipped:
        return ("historical comparison was not requested",)
    if run.series_baseline:
        return ("initial benchmark series baselines contain absolute timings only",)
    reasons = []
    if a != b:
        return ("observations belong to different collection units; cross-unit comparisons are absolute-only",)
    suite = next(item for item in run.plan.suites if item.name == a)
    if numerator[0] != denominator[0] and numerator[1] != denominator[1]:
        reasons.append("workload IDs differ within the semantic contract")
    if numerator[0] != denominator[0]:
        compilation = dict(suite.compilation)
        if run.plan.history_policy == "compatible":
            if first.harness_sha256 is None or first.harness_sha256 != second.harness_sha256:
                reasons.append("measurement harness differs or is unknown")
            if dict(first.context).get("gate-command") != dict(second.context).get("gate-command"):
                reasons.append("correctness protocols differ")
        if compilation.get(numerator[0]) != compilation.get(denominator[0]):
            reasons.append("compilation commands differ; flag equivalence is not established")
    # Defaults do not demand whole-inventory equality. Explicit consumer
    # compatibility constraints remain authoritative, including stricter ones.
    result = compare_provenance(first, second, fields=_comparison_fields(suite))
    reasons.extend(f"{item.field}: differs or is unknown" for item in result.differences)
    if left.policy.count_for(numerator[1]) != right.policy.count_for(denominator[1]):
        reasons.append("sample counts differ")
    for source in (first, second):
        host = parse_host(dict(source.context)["host"].encode("utf-8"))
        if any(getattr(host, key) is None for key in ("os", "architecture", "cpu", "physical_cores", "logical_threads", "memory_bytes")):
            reasons.append("required host observations are unknown")
    return tuple(dict.fromkeys(reasons))


def validate_suite_policy(evidence: Evidence, plan: SuiteMeasurementPlan, *, release: bool = False) -> SuiteRun:
    """Require the same declared suite plan and enforce workload eligibility for release comparisons."""
    suite = _parse_suite(evidence, declaration=deterministic_json(plan.document()))
    if release and not suite.run.current_only:
        _require_release_comparison(suite)
    return suite.run


def _require_release_comparison(suite: _ParsedSuite) -> None:
    run = suite.run
    sources = dict(suite.evidence.sources)
    pair = ReleasePair(dict(sources["current"].context)["release"], dict(sources["baseline"].context)["release"])
    if pair.current == pair.baseline:
        raise ValueError("same-release acquisitions cannot be promoted as release comparisons")
    if run.plan.history_policy == "compatible":
        # The complete current inventory is required independently. Eligibility
        # gates individual ratios, including when none can be published.
        return
    phases = dict(run.phases)
    shared = set(phases["baseline"].policy.expected) & set(phases["current"].policy.expected)
    eligible = False
    for full_id in shared:
        a, _, _ = run.observation("baseline", full_id)
        b, _, _ = run.observation("current", full_id)
        if a != b:
            continue
        reasons = comparison_for_run(run, ("baseline", full_id), ("current", full_id))
        if reasons:
            raise ValueError(f"release workload {full_id} is ineligible: {reasons}")
        eligible = True
    if not eligible:
        raise ValueError("release comparison has no eligible shared workloads; retain as absolute evidence")


def history_notes(run: SuiteRun) -> list[str]:
    """Describe omitted comparisons even when no ratio column was requested."""
    history = run.history
    if history is None or history.previous is None or run.plan.benchmark_series is None:
        return []
    old = {key for _, group in history.previous.series.workloads for key in group}
    current = {key for _, group in run.plan.benchmark_series.workloads for key in group}
    notes = [f"- {_markdown_text(key)}: retired workload." for key in sorted(old - current)]
    for unit, suite in zip(run.units, run.plan.suites, strict=True):
        decision = unit["availability"]["baseline"]
        for key in dict(run.plan.benchmark_series.workloads)[suite.name]:
            if decision["state"] != "available":
                reasons = (decision["reason"],)
            elif key not in dict(history.previous.series.workloads)[suite.name]:
                reasons = ("new workload",)
            else:
                reasons = comparison_for_run(run, ("baseline", key), ("current", key))
            if reasons:
                notes.append(f"- {_markdown_text(key)}: {_markdown_text('; '.join(reasons))}.")
    return ["", "Historical comparisons omitted", "", *notes] if notes else []


def _suite_body(parsed: _ParsedSuite) -> list[str]:
    """Render the same validated measurements for a standalone report or one scheduled trial."""
    run = parsed.run
    phases = ("current",) if run.current_only else ("baseline", "current")
    if run.first_release:
        introduction = (
            "First-release benchmark acquisition. This release has no published predecessor. "
            "The measured source is a working-tree snapshot. The listed revision is its base commit, "
            "and the measured source SHA-256 identifies the snapshot."
        )
    elif run.comparison_skipped:
        assert run.plan.benchmark_series is not None
        introduction = (
            f"Benchmark series `{run.plan.benchmark_series.name}`. Historical comparison was not requested. "
            "Current timings include uncertainty intervals. The revision identifies the base commit of the measured working-tree snapshot."
        )
    elif run.series_baseline:
        assert run.plan.benchmark_series is not None
        introduction = (
            f"Initial baseline for benchmark series `{run.plan.benchmark_series.name}`. Timings include uncertainty intervals. "
            "The revision identifies the base commit and the source SHA-256 identifies the measured working-tree snapshot."
        )
    else:
        introduction = "Ratios are point estimates within one accepted paired suite. Marginal timing intervals do not establish significance."
    lines = [introduction, *history_notes(run)]
    observations = {(name, phase): (sample, source) for name, phase, sample, source in run.observations}
    for suite, unit in zip(run.plan.suites, parsed.units, strict=True):
        lines.extend(
            [
                "",
                f"## {_markdown_text(suite.name)}",
                "",
                f"Semantic contract: {_markdown_text(suite.contract)}. Collection session: `{unit['session']}`.",
                f"Collection interval (Unix ns): {unit['started_ns']}–{unit['finished_ns']}.",
                "Acquisition: " + ("retained from validated checkpoint." if suite.name in parsed.reused else "newly collected."),
            ]
        )
        for phase in phases:
            decision = unit["availability"][phase]
            lines.append(f"- {phase}: {decision['state']} — {decision['reason']}; release {decision['release']}; revision `{decision['source']['revision']}`.")
            if (suite.name, phase) in observations:
                _, source = observations[(suite.name, phase)]
                lines.append(f"  Source SHA-256: `{source.source_sha256}`; harness SHA-256: `{source.harness_sha256}`; scientific gate: passed.")
        policy = suite.measurement.baseline.policy
        cases = {
            phase: {case.full_id: case for case in observations[(suite.name, phase)][0].cases} if (suite.name, phase) in observations else {}
            for phase in phases
        }
        for statistic in policy.statistics:
            lines.extend(("", f"### {statistic.title()} ({policy.unit})", ""))
            if run.current_only:
                lines.extend(("| Workload | Current |", "| --- | --- |"))
                for full_id, case in sorted(cases["current"].items()):
                    lines.append(f"| {_markdown_text(full_id)} | {_format_estimate(case.estimate(statistic), policy.unit)} |")
                continue
            lines.extend(("| Workload | Baseline | Current | Baseline / current |", "| --- | --- | --- | --- |"))
            for full_id in sorted(set(cases["baseline"]) | set(cases["current"])):
                cells = [_markdown_text(full_id)]
                for phase in ("baseline", "current"):
                    case = cases[phase].get(full_id)
                    cells.append(_format_estimate(case.estimate(statistic), policy.unit) if case else "unavailable")
                reasons = (
                    comparison_for_run(run, ("baseline", full_id), ("current", full_id))
                    if all(full_id in cases[phase] for phase in cases)
                    else ("one-sided workload",)
                )
                cells.append(
                    "unavailable — " + _markdown_text("; ".join(reasons))
                    if reasons
                    else f"{Comparison(full_id, cases['baseline'][full_id].estimate(statistic), cases['current'][full_id].estimate(statistic)).speedup:.6g}"
                )
                lines.append("| " + " | ".join(cells) + " |")
    return lines


def publication_inputs(root: Path, evidence: Evidence) -> tuple[dict[str, bytes], list[GlobCheck]]:
    """Capture current declared scientific inputs for ordinary publication checks."""

    run = parse_suite_run(evidence)
    inputs: dict[str, bytes] = {}
    checks = []
    suites = {suite.name: suite for suite in run.plan.suites}
    for name, phase, _sample, source in run.observations:
        suite = suites[name]
        context = dict(source.context)
        case_sensitive = _inventory_case_sensitive(context)
        selections = []
        if phase == "current":
            selections.extend(
                [
                    (suite.measurement.phase_sources("current"), "source-inventory", source.source_sha256),
                    (suite.measurement.measurement.workloads, "workload-inventory", context["workload-sha256"]),
                ]
            )
        if phase == "current" or suite.measurement.harness_mode == "common":
            selections.append((suite.measurement.harness, "harness-inventory", source.harness_sha256))
        for patterns, key, expected in selections:
            inventory = _inventory(root, patterns, case_sensitive=case_sensitive)
            if list(inventory) != json.loads(context[key]) or fingerprint_files(root, tuple(map(Path, inventory))) != expected:
                raise ValueError(f"current {name} {key} differs from measured inputs")
            checks.append(GlobCheck(patterns, inventory, case_sensitive=case_sensitive))
            inputs.update({path: _path(root, path).read_bytes() for path in inventory})
            if fingerprint_files(root, tuple(map(Path, inventory))) != expected:
                raise ValueError("suite publication inputs changed during planning")
    return inputs, checks
