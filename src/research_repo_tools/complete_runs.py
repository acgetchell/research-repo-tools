"""Complete Criterion runs with semantic identities and phase-owned named series."""

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import EllipsisType
from typing import Any, Literal

from research_repo_tools.criterion import Estimate, Statistic, Unit, _format_estimate, _markdown_text, _positive, _statistic, _unit, parse_estimate
from research_repo_tools.evidence import Evidence, Provenance, _digest, _load_json, _object, _string, compare_provenance, deterministic_json, serialize_evidence
from research_repo_tools.publication import _publication_name, _relative_link
from research_repo_tools.release_pairs import ReleasePair
lazy from research_repo_tools.scheduled_runs import ScheduledRun
lazy from research_repo_tools.suite_runs import SuiteRun

__all__ = [
    "LEGACY_RUN_SCHEMA",
    "RUN_SCHEMA",
    "RUN_SCHEMAS",
    "RUN_SCHEMA_V2",
    "RUN_SCHEMA_V3",
    "RUN_SCHEMA_V4",
    "RUN_SCHEMA_V5",
    "RUN_SCHEMA_V6",
    "RUN_SCHEMA_V7",
    "ratio_incompatibilities",
    "CompleteCase",
    "CompletePolicy",
    "CompleteRun",
    "CompleteSample",
    "RunSeries",
    "PerCaseCounts",
    "UniformCount",
    "collect_complete_sample",
    "parse_policy",
    "parse_run",
    "render_run",
    "run_identity",
    "serialize_policy",
    "serialize_run",
    "validate_run_evidence",
]

RUN_SCHEMA = "research-repo-tools/complete-run/v1"
LEGACY_RUN_SCHEMA = RUN_SCHEMA
RUN_SCHEMA_V2 = "research-repo-tools/complete-run/v2"
RUN_SCHEMA_V3 = "research-repo-tools/complete-run/v3"
RUN_SCHEMA_V4 = "research-repo-tools/complete-run/v4"
RUN_SCHEMA_V5 = "research-repo-tools/complete-run/v5"
RUN_SCHEMA_V6 = "research-repo-tools/complete-run/v6"
RUN_SCHEMA_V7 = "research-repo-tools/complete-run/v7"
RUN_SCHEMAS = (RUN_SCHEMA, RUN_SCHEMA_V2, RUN_SCHEMA_V3, RUN_SCHEMA_V4, RUN_SCHEMA_V5, RUN_SCHEMA_V6, RUN_SCHEMA_V7)


def _array(value: object, context: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{context} must be an array")
    return value


def _integer(value: object, context: str) -> int:
    if type(value) is not int:
        raise ValueError(f"{context} must be an integer")
    return value


def _names(values, context: str) -> tuple[str, ...]:
    if isinstance(values, str):
        raise ValueError(f"{context} requires a sequence")
    result = tuple(_string(item, context) for item in values)
    if not result or len(set(result)) != len(result):
        raise ValueError(f"{context} must be nonempty and unique")
    return result


def _sample_count(value: object) -> int:
    if type(value) is not int or value < 2:
        raise ValueError("sample count must be an integer of at least two")
    return value


@dataclass(frozen=True, slots=True)
class UniformCount:
    """One sample count shared by every workload."""

    count: int

    def __post_init__(self) -> None:
        _sample_count(self.count)


@dataclass(frozen=True, slots=True)
class PerCaseCounts:
    """A nonempty set of unique workload IDs and their sample counts."""

    assignments: tuple[tuple[str, int], ...]

    def __post_init__(self) -> None:
        counts = []
        for item in self.assignments:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise ValueError("sample counts require full ID/count pairs")
            counts.append((_string(item[0], "sample count full ID"), _sample_count(item[1])))
        if not counts:
            raise ValueError("per-case sample counts must be nonempty")
        if len(dict(counts)) != len(counts):
            raise ValueError("sample count assignments must be unique")
        object.__setattr__(self, "assignments", tuple(sorted(counts)))


type Sampling = UniformCount | PerCaseCounts


@dataclass(frozen=True, slots=True)
class _SampleSettings:
    _sampling: Sampling
    statistics: tuple[Statistic, ...]
    confidence_level: float
    unit: Unit

    def __post_init__(self) -> None:
        if not isinstance(self.sampling, UniformCount | PerCaseCounts):
            raise TypeError("sampling requires a uniform count or per-case counts")
        statistics = tuple(sorted(_statistic(item) for item in _names(self.statistics, "statistics")))
        level = _positive(self.confidence_level, "confidence level")
        if level >= 1:
            raise ValueError("confidence level must lie strictly between zero and one")
        _unit(self.unit)
        object.__setattr__(self, "statistics", statistics)
        object.__setattr__(self, "confidence_level", level)

    @property
    def sampling(self) -> Sampling:
        """Return the validated choice of uniform or per-workload counts."""
        return self._sampling

    @property
    def sample_count(self) -> int | None:
        return self.sampling.count if isinstance(self.sampling, UniformCount) else None

    @property
    def sample_counts(self) -> tuple[tuple[str, int], ...]:
        return self.sampling.assignments if isinstance(self.sampling, PerCaseCounts) else ()


def _sampling_choice(
    sample_count: int | None | EllipsisType,
    sample_counts: tuple[tuple[str, int], ...] | None,
    sampling: Sampling | None,
    original: Sampling,
) -> Sampling:
    if sampling is not None:
        if sample_count is not ... or sample_counts is not None:
            raise ValueError("choose exactly one of sampling, sample_count or sample_counts")
        return sampling
    # dataclasses.replace supplies the stored choice when changing a legacy keyword.
    if sample_count is None:
        if sample_counts is None and isinstance(original, PerCaseCounts):
            return original
        return PerCaseCounts(sample_counts or ())
    if sample_count is not ...:
        if bool(sample_counts):
            raise ValueError("choose exactly one of sample_count or sample_counts")
        return UniformCount(sample_count)
    if sample_counts is not None and (sample_counts or isinstance(original, PerCaseCounts)):
        return PerCaseCounts(sample_counts)
    return original


@dataclass(frozen=True, slots=True, init=False)
class CompletePolicy(_SampleSettings):
    """Exact inventory with either one count or exhaustive per-case assignments."""

    expected: tuple[str, ...]

    def __init__(
        self,
        expected: tuple[str, ...],
        sample_count: int | None | EllipsisType = ...,
        statistics: tuple[Statistic, ...] = ("mean", "median"),
        confidence_level: float = 0.95,
        unit: Unit = "ns",
        *,
        sample_counts: tuple[tuple[str, int], ...] | None = None,
        sampling: Sampling | None = None,
        _sampling: Sampling = UniformCount(100),
    ) -> None:
        expected = tuple(sorted(_names(expected, "expected full IDs")))
        sampling = _sampling_choice(sample_count, sample_counts, sampling, _sampling)
        if isinstance(sampling, PerCaseCounts):
            ids = set(dict(sampling.assignments))
            if ids != set(expected):
                raise ValueError(f"sample count inventory differs: missing={sorted(set(expected) - ids)}, unexpected={sorted(ids - set(expected))}")
        _SampleSettings.__init__(self, sampling, statistics, confidence_level, unit)
        object.__setattr__(self, "expected", expected)

    def count_for(self, full_id: str) -> int:
        """Return the exact required count; reject IDs outside this policy."""
        if full_id not in self.expected:
            raise ValueError(f"unexpected sample count full ID: {full_id}")
        return self.sampling.count if isinstance(self.sampling, UniformCount) else dict(self.sampling.assignments)[full_id]


def _policy_document(policy: CompletePolicy) -> dict[str, object]:
    return {
        "expected": policy.expected,
        "sample_count": policy.sample_count,
        "sample_counts": dict(policy.sample_counts),
        "statistics": policy.statistics,
        "confidence_level": policy.confidence_level,
        "unit": policy.unit,
    }


def serialize_policy(policy: CompletePolicy) -> bytes:
    """Serialize the complete v2 policy for phase provenance without raw samples."""
    return json.dumps(_policy_document(policy), ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def parse_policy(payload: bytes) -> CompletePolicy:
    """Parse a strict v2 policy, including exhaustive count assignments."""
    return _parse_policy(_load_json(payload, "sampling policy"))


def _parse_policy(value: object, *, legacy: bool = False) -> CompletePolicy:
    keys = {"expected", "sample_count", "statistics", "confidence_level", "unit"}
    raw = _object(value, "policy", keys if legacy else keys | {"sample_counts"})
    return CompletePolicy(
        tuple(_array(raw["expected"], "expected")),
        None if not legacy and raw["sample_count"] is None else _integer(raw["sample_count"], "sample count"),
        tuple(_statistic(item) for item in _array(raw["statistics"], "statistics")),
        _positive(raw["confidence_level"], "confidence level"),
        _unit(raw["unit"]),
        sample_counts=() if legacy else tuple((key, _sample_count(value)) for key, value in _object(raw["sample_counts"], "sample counts").items()),
    )


@dataclass(frozen=True, slots=True)
class CompleteCase:
    """Original Criterion files; semantic ID and portable storage path stay separate."""

    storage_path: str
    benchmark: bytes
    estimates: bytes
    sample: bytes
    raw_files: tuple[tuple[str, bytes], ...] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        _publication_name(self.storage_path)
        if any(not isinstance(value, bytes) for value in (self.benchmark, self.estimates, self.sample)):  # ty: ignore[redundant-condition-strict]  Runtime boundary also protects untyped callers.
            raise TypeError("Criterion files must be immutable bytes")
        from research_repo_tools.criterion_baselines import _raw_files

        raw_files = tuple((name, payload) for name, payload in self.raw_files)
        names = tuple(name for name, _ in raw_files)
        _raw_files(("benchmark.json", "estimates.json", "sample.json", *names))
        for name, payload in raw_files:
            if not isinstance(payload, bytes):
                raise TypeError("Criterion raw files require immutable bytes")
            _load_json(payload, name)
        object.__setattr__(self, "raw_files", tuple(sorted(raw_files)))
        _ = self.full_id
        raw = _object(_load_json(self.sample, "Criterion raw sample"), "Criterion raw sample")
        iters, times = (_array(raw.get(key), key) for key in ("iters", "times"))
        if len(iters) < 2 or len(iters) != len(times):
            raise ValueError("raw sample requires matching iterations and times with at least two samples")
        for iterations, elapsed in zip(iters, times, strict=True):
            count = _positive(iterations, "sample iterations")
            if not count.is_integer():
                raise ValueError("sample iterations must be whole numbers")
            _positive(_positive(elapsed, "sample time") / count, "sample time per iteration")
        _object(_load_json(self.estimates, "Criterion estimates"), "Criterion estimates")

    @property
    def full_id(self) -> str:
        """Read the retained workload ID from the Criterion benchmark metadata."""
        return _string(_object(_load_json(self.benchmark, "Criterion benchmark"), "Criterion benchmark").get("full_id"), "Criterion full_id")

    @property
    def sample_count(self) -> int:
        """Count the retained Criterion iteration observations."""
        return len(_array(_object(_load_json(self.sample, "Criterion sample"), "Criterion sample")["iters"], "iters"))

    def estimate(self, statistic: Statistic) -> Estimate:
        """Read the retained point estimate and interval for the selected statistic."""
        return parse_estimate(self.estimates, statistic=statistic)


@dataclass(frozen=True, slots=True)
class CompleteSample:
    """Retained Criterion cases for one phase under a single workload policy."""

    policy: CompletePolicy
    cases: tuple[CompleteCase, ...]

    def __post_init__(self) -> None:
        cases = tuple(self.cases)
        if not isinstance(self.policy, CompletePolicy) or any(not isinstance(case, CompleteCase) for case in cases):  # ty: ignore[redundant-condition-strict]  Runtime boundary also protects untyped callers.
            raise TypeError("complete samples require a policy and complete cases")
        ids = _names((case.full_id for case in cases), "measured full IDs")
        _names((case.storage_path for case in cases), "storage paths")
        if set(ids) != set(self.policy.expected):
            raise ValueError(
                f"benchmark inventory differs: missing={sorted(set(self.policy.expected) - set(ids))}, unexpected={sorted(set(ids) - set(self.policy.expected))}"
            )
        for case in cases:
            count = self.policy.count_for(case.full_id)
            if case.sample_count != count:
                raise ValueError(f"{case.full_id}: expected {count} raw samples, got {case.sample_count}")
            for statistic in self.policy.statistics:
                estimate = case.estimate(statistic)
                if estimate.confidence_level != self.policy.confidence_level:
                    raise ValueError(f"{case.full_id}: {statistic} requires a complete interval at confidence {self.policy.confidence_level}")
        object.__setattr__(self, "cases", tuple(sorted(cases, key=lambda case: case.full_id)))


def collect_complete_sample(criterion_dir: Path, sample: str, policy: CompletePolicy, *, raw_files: tuple[str, ...] = ()) -> CompleteSample:
    """Reject incomplete inventories and unsafe trees; never infer IDs from paths."""
    from research_repo_tools.criterion_baselines import _CORE_FILES, _raw_files

    selected = _raw_files((*_CORE_FILES, *raw_files))
    _publication_name(sample)
    if "/" in sample:
        raise ValueError("sample must be a single component")
    if criterion_dir.is_symlink() or criterion_dir.is_junction() or not criterion_dir.is_dir():
        raise ValueError("Criterion root must be an existing regular directory")
    cases = []
    required = {"benchmark.json", "estimates.json", "sample.json"}

    def fail(error: OSError) -> None:
        raise error

    for directory, directories, files in criterion_dir.walk(on_error=fail):
        for name in (*directories, *files):
            if (directory / name).is_symlink() or (directory / name).is_junction():
                raise ValueError("Criterion tree contains a symlink or junction")
        # A group (or the root) can share the sample name. Native row files
        # identify samples; empty leaves still fail as incomplete samples.
        if directory != criterion_dir and directory.name == sample and (required.intersection(files) or not directories):
            if not required <= set(files):
                raise ValueError(f"incomplete Criterion sample: {directory}")
            if any(not (directory / name).is_file() for name in selected):
                raise ValueError(f"Criterion sample requires regular JSON files: {directory}")
            cases.append(
                CompleteCase(
                    directory.parent.relative_to(criterion_dir).as_posix(),
                    *((directory / name).read_bytes() for name in _CORE_FILES),
                    raw_files=tuple((name, (directory / name).read_bytes()) for name in raw_files),
                )
            )
    return CompleteSample(policy, tuple(cases))


@dataclass(frozen=True, slots=True)
class RunSeries:
    """A report view into one measured phase, including reused reference series."""

    name: str
    phase: str
    rows: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        _string(self.name, "series name")
        if self.phase not in {"baseline", "current"}:
            raise ValueError("series phase must be baseline or current")
        rows = tuple((_string(label, "row label"), _string(full_id, "full ID")) for label, full_id in self.rows)
        _names((label for label, _ in rows), "series row labels")
        object.__setattr__(self, "rows", tuple(sorted(rows)))


@dataclass(frozen=True, slots=True)
class CompleteRun:
    """Baseline and current samples with the series and compatibility fields used to compare them."""

    phases: tuple[tuple[str, CompleteSample], ...]
    series: tuple[RunSeries, ...]
    compatible: tuple[str, ...] = ("harness_sha256",)
    schema: str = field(default=RUN_SCHEMA, kw_only=True)
    harness_mode: str = field(default="common", kw_only=True)

    def __post_init__(self) -> None:
        if self.schema not in (RUN_SCHEMA, RUN_SCHEMA_V2, RUN_SCHEMA_V3):
            raise ValueError("unsupported complete run schema")
        if self.harness_mode not in {"common", "independent"} or (self.schema != RUN_SCHEMA_V3 and self.harness_mode != "common"):
            raise ValueError("independent acquisition requires complete-run v3")
        phases = tuple((name, sample) for name, sample in self.phases)
        if len(phases) != 2 or {name for name, _ in phases} != {"baseline", "current"}:
            raise ValueError("complete run requires exactly baseline and current phases")
        if any(not isinstance(sample, CompleteSample) for _, sample in phases):  # ty: ignore[redundant-condition-strict]  Runtime boundary also protects untyped callers.
            raise TypeError("run phases require complete samples")
        if self.schema != RUN_SCHEMA_V3 and any(case.raw_files for _, sample in phases for case in sample.cases):
            raise ValueError("supplemental raw retention requires complete-run v3")
        policies = [sample.policy for _, sample in phases]
        if self.schema == LEGACY_RUN_SCHEMA and (any(p.sample_count is None for p in policies) or policies[0].sample_count != policies[1].sample_count):
            raise ValueError("v1 run phases require matching uniform sample counts")
        if any((p.statistics, p.confidence_level, p.unit) != (policies[0].statistics, policies[0].confidence_level, policies[0].unit) for p in policies):
            raise ValueError("run phases require matching measurement policies")
        series = tuple(self.series)
        if any(not isinstance(item, RunSeries) for item in series):  # ty: ignore[redundant-condition-strict]  Runtime boundary also protects untyped callers.
            raise TypeError("run series must be RunSeries instances")
        _names((item.name for item in series), "series names")
        for item in series:
            available = {case.full_id for case in dict(phases)[item.phase].cases}
            if any(full_id not in available for _, full_id in item.rows):
                raise ValueError(f"series {item.name} refers to an unmeasured full ID in phase {item.phase}")
        compatible = _names(self.compatible, "compatible fields")
        if "harness_sha256" not in compatible:
            raise ValueError("complete runs require common harness compatibility")
        unknown = Provenance("0" * 40)
        compare_provenance(unknown, unknown, fields=compatible)
        object.__setattr__(self, "phases", tuple(sorted(phases)))
        object.__setattr__(self, "series", series)
        object.__setattr__(self, "compatible", tuple(sorted(compatible)))


def _sample_document(sample: CompleteSample, schema: str = RUN_SCHEMA_V3) -> dict[str, object]:
    return {
        "policy": {key: value for key, value in _policy_document(sample.policy).items() if schema != LEGACY_RUN_SCHEMA or key != "sample_counts"},
        "cases": [
            {
                "storage_path": case.storage_path,
                **({"raw_files": {name: base64.b64encode(data).decode("ascii") for name, data in case.raw_files}} if schema == RUN_SCHEMA_V3 else {}),
                **{key: base64.b64encode(getattr(case, key)).decode("ascii") for key in ("benchmark", "estimates", "sample")},
            }
            for case in sample.cases
        ],
    }


def serialize_run(run: CompleteRun) -> bytes:
    """Encode a complete benchmark run with its schema, phases, and series in deterministic JSON."""
    return deterministic_json(
        {
            "schema": run.schema,
            **({"harness_mode": run.harness_mode} if run.schema == RUN_SCHEMA_V3 else {}),
            "compatible": run.compatible,
            "series": [{"name": series.name, "phase": series.phase, "rows": dict(series.rows)} for series in run.series],
            "phases": {name: _sample_document(sample, run.schema) for name, sample in run.phases},
        }
    )


def _parse_complete_sample(value: object, schema: str = RUN_SCHEMA_V3) -> CompleteSample:
    modern = schema == RUN_SCHEMA_V3
    phase = _object(value, "phase", {"policy", "cases"})
    parsed_policy = _parse_policy(phase["policy"], legacy=schema == LEGACY_RUN_SCHEMA)
    cases = []
    for item in _array(phase["cases"], "cases"):
        case = _object(item, "case", {"storage_path", "benchmark", "estimates", "sample"} | ({"raw_files"} if modern else set()))
        try:
            files = tuple(base64.b64decode(_string(case[key], key), validate=True) for key in ("benchmark", "estimates", "sample"))
        except binascii.Error as error:
            raise ValueError("invalid base64 Criterion file") from error
        try:
            extra = tuple(
                (name, base64.b64decode(_string(data, name), validate=True)) for name, data in _object(case.get("raw_files", {}), "raw files").items()
            )
        except binascii.Error as error:
            raise ValueError("invalid base64 Criterion file") from error
        cases.append(CompleteCase(_string(case["storage_path"], "storage path"), *files, raw_files=extra))
    return CompleteSample(parsed_policy, tuple(cases))


def parse_run(payload: bytes) -> CompleteRun:
    """Validate retained benchmark phases and series against a supported complete-run schema."""
    document = _object(_load_json(payload, "complete run"), "complete run")
    modern = document.get("schema") == RUN_SCHEMA_V3
    raw = _object(document, "complete run", {"schema", "compatible", "series", "phases"} | ({"harness_mode"} if modern else set()))
    if raw["schema"] not in RUN_SCHEMAS:
        raise ValueError("unsupported complete run schema")
    phases = []
    for name, value in _object(raw["phases"], "phases").items():
        phases.append((name, _parse_complete_sample(value, _string(raw["schema"], "run schema"))))
    series = []
    for item in _array(raw["series"], "series"):
        row = _object(item, "series", {"name", "phase", "rows"})
        series.append(
            RunSeries(
                _string(row["name"], "name"),
                _string(row["phase"], "phase"),
                tuple((label, _string(full_id, "full ID")) for label, full_id in _object(row["rows"], "rows").items()),
            )
        )
    return CompleteRun(
        tuple(phases),
        tuple(series),
        tuple(_array(raw["compatible"], "compatible")),
        schema=_string(raw["schema"], "run schema"),
        harness_mode=_string(raw["harness_mode"], "harness mode") if modern else "common",
    )


def validate_run_evidence(evidence: Evidence) -> CompleteRun | SuiteRun | ScheduledRun:
    """Validate evidence and return its schema-specific view.

    Narrow the result by type before accessing phase/series views: ScheduledRun
    retains separate trials and requires explicit selection with select_trial.
    """
    if evidence.payload_schema == RUN_SCHEMA_V5:
        from research_repo_tools.scheduled_runs import parse_scheduled_run

        return parse_scheduled_run(evidence)
    if evidence.payload_schema in {RUN_SCHEMA_V4, RUN_SCHEMA_V6, RUN_SCHEMA_V7}:
        from research_repo_tools.suite_runs import parse_suite_run

        return parse_suite_run(evidence)
    if evidence.payload_schema not in RUN_SCHEMAS:
        raise ValueError("requires complete-run evidence")
    run = parse_run(evidence.payload)
    if run.schema != evidence.payload_schema:
        raise ValueError("complete run payload and envelope schemas differ")
    sources = dict(evidence.sources)
    if set(sources) != {"baseline", "current"}:
        raise ValueError("run provenance requires baseline and current sources")
    for phase, source in sources.items():
        context = dict(source.context)
        if run.schema in (RUN_SCHEMA_V2, RUN_SCHEMA_V3):
            if "sampling-policy" not in context:
                raise ValueError("run provenance missing sampling-policy")
            if parse_policy(context["sampling-policy"].encode("utf-8")) != dict(run.phases)[phase].policy:
                raise ValueError("retained sampling policy differs from complete policy")
        if "discovery-inventory" in context:
            from research_repo_tools.criterion_inventory import parse_inventory

            if parse_inventory(context["discovery-inventory"].encode("utf-8")).expected != dict(run.phases)[phase].policy.expected:
                raise ValueError("retained discovered inventory differs from complete policy")
        _validate_sample_source(source, phase)
    ReleasePair(dict(sources["current"].context)["release"], dict(sources["baseline"].context)["release"])
    compatibility = compare_provenance(sources["baseline"], sources["current"], fields=run.compatible)
    if run.harness_mode == "common" and not compatibility.compatible:
        raise ValueError(f"required run provenance differs or is unknown: {compatibility.differences}")
    if run.schema == RUN_SCHEMA_V3:
        from research_repo_tools.common_measurement import validate_acquisition

        validate_acquisition(evidence, run)
    return run


def _validate_sample_source(source: Provenance, phase: str) -> None:
    """Validate common observation provenance before schema-specific consumers."""
    context = dict(source.context)
    if source.source_sha256 is None or context.get("phase") != phase or context.get("gate-status") != "passed":
        raise ValueError("run requires source identity and a passed gate attributed to each phase")
    for key in (
        "command",
        "environment",
        "gate-command",
        "host",
        "source-inventory",
        "harness-inventory",
        "release",
        "original-source-sha256",
        "original-source-inventory",
    ):
        if key not in context:
            raise ValueError(f"run provenance missing {key}")
    if context.get("fingerprint-schema") != "research-repo-tools/files/v1":
        raise ValueError("complete runs require the shared file fingerprint framing")
    _digest(context["original-source-sha256"], "original source fingerprint")
    from research_repo_tools.host_metadata import parse_host

    parse_host(context["host"].encode("utf-8"))
    for key in ("command", "gate-command", "source-inventory", "harness-inventory", "original-source-inventory"):
        values = _array(_load_json(context[key].encode("utf-8"), key), key)
        if not values:
            raise ValueError(f"{key} must not be empty")
        for value in values:
            _string(value, key)
    environment = _object(_load_json(context["environment"].encode("utf-8"), "environment"), "environment")
    from research_repo_tools.criterion_inventory import _environment

    _environment(environment.items())


def ratio_incompatibilities(evidence: Evidence) -> tuple[str, ...]:
    """Derive v3 ratio eligibility from retained observations, never a stored verdict.

    Valid v1/v2 evidence returns an empty tuple without assessing ratio eligibility.
    """
    run = validate_run_evidence(evidence)
    if run.schema in {RUN_SCHEMA_V4, RUN_SCHEMA_V5, RUN_SCHEMA_V6, RUN_SCHEMA_V7}:
        return ("suite evidence requires observation-level comparison eligibility",)
    if run.schema != RUN_SCHEMA_V3:
        return ()
    sources = dict(evidence.sources)
    assert isinstance(run, CompleteRun)
    fields = set(run.compatible)
    fields.update(("context.host", "context.workload-sha256", "context.environment"))
    result = compare_provenance(sources["baseline"], sources["current"], fields=tuple(sorted(fields)))
    reasons = [f"{item.field}: differs or is unknown" for item in result.differences]
    from research_repo_tools.host_metadata import parse_host

    for phase, source in sources.items():
        host = parse_host(dict(source.context)["host"].encode("utf-8"))
        for attribute in ("os", "architecture", "cpu", "physical_cores", "logical_threads", "memory_bytes"):
            if getattr(host, attribute) is None:
                reasons.append(f"{phase} host {attribute} is unknown")
    left, right = (dict(run.phases)[phase].policy for phase in ("baseline", "current"))
    if left != right:
        reasons.append("phase sampling policies or inventories differ")
    if not set(left.expected) & set(right.expected):
        reasons.append("no common benchmark IDs")
    return tuple(reasons)


def run_identity(evidence: Evidence) -> str:
    """Versioned length framing over the exact retained payload and envelope."""
    validate_run_evidence(evidence)
    digest = hashlib.sha256(b"research-repo-tools/run-id/v1\0")
    for data in serialize_evidence(evidence):
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def _render_run_v1(evidence: Evidence, *, title: str = "Benchmark timings") -> bytes:
    """Frozen timing presentation for validating immutable renderer-1 histories."""
    run = validate_run_evidence(evidence)
    if isinstance(run, ScheduledRun):
        raise ValueError("select an explicit trial before using a legacy presentation")
    phases = dict(run.phases)
    cases = {phase: {case.full_id: case for case in sample.cases} for phase, sample in run.phases}
    rows = [(series, dict(series.rows)) for series in run.series]
    policy = phases["baseline"].policy
    labels = sorted({label for series in run.series for label, _ in series.rows})
    lines = [
        f"# {_markdown_text(title)}",
        "",
        f"Run: `{run_identity(evidence)}`",
        "",
        "Intervals are marginal timing intervals. No significance or ratio interval is inferred.",
        "",
    ]
    for series in run.series:
        source = dict(evidence.sources)[series.phase]
        lines.append(
            f"- {_markdown_text(series.name)}: measured in **{series.phase}** phase ({_markdown_text(dict(source.context)['release'])}), revision `{source.revision}`."
        )
    for statistic in policy.statistics:
        lines.extend(
            [
                "",
                f"## {statistic.title()} ({policy.unit})",
                "",
                "| Case | " + " | ".join(_markdown_text(series.name) for series in run.series) + " |",
                "| --- |" + " --- |" * len(run.series),
            ]
        )
        for label in labels:
            cells = []
            for series, mapping in rows:
                full_id = mapping.get(label)
                case = cases[series.phase].get(full_id) if full_id is not None else None
                cells.append("—" if case is None else _format_estimate(case.estimate(statistic), policy.unit))
            lines.append(f"| {_markdown_text(label)} | " + " | ".join(cells) + " |")
    return ("\n".join(lines) + "\n").encode("utf-8")


_CREDENTIAL = re.compile(r"token|password|passwd|secret|credential|authorization|(?:api|access|private)[-_]?key", re.IGNORECASE)


def _recorded_command(value: str, secrets: tuple[str, ...]) -> str:
    """Display recorded argv without interpreting it as shell or Markdown code."""
    arguments = _array(_load_json(value.encode("utf-8"), "command"), "command")
    displayed = []
    hide_next = False
    hide_rest = False
    executable = arguments[0].replace("\\", "/").rsplit("/", 1)[-1].casefold()
    if executable in {"env", "env.exe"} and len(arguments) > 1:
        executable = arguments[1].replace("\\", "/").rsplit("/", 1)[-1].casefold()
    powershell = executable in {"pwsh", "pwsh.exe", "powershell", "powershell.exe"}
    command_shell = executable in {"cmd", "cmd.exe"}
    posix_shell = executable.removesuffix(".exe") in {"sh", "bash", "dash", "ash", "ksh", "zsh"}
    for argument in arguments:
        posix_command = posix_shell and re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", argument) is not None
        if hide_next or hide_rest:
            displayed.append("[redacted]")
            hide_next = False
        elif "://" in argument:
            # URLs may contain userinfo, signed query parameters or path tokens.
            displayed.append("[URL omitted]")
        elif _CREDENTIAL.search(argument):
            key, separator, _ = argument.partition("=")
            if separator and re.fullmatch(r"[-\w]+", key):
                displayed.append(f"{key}=[redacted]")
            elif re.fullmatch(r"-[\w-]+", argument):
                displayed.append(argument)
                hide_next = True
            else:
                displayed.append("[redacted]")
        elif (
            argument.casefold() in {"-c", "-e", "--eval", "--command", "-command", "-encodedcommand"}
            or (
                powershell
                and argument.startswith(("-", "/"))
                and (key := argument.lstrip("-/").casefold())
                and ("command".startswith(key) or "encodedcommand".startswith(key) or key in {"ec", "cwa", "commandwithargs"})
            )
            or posix_command
            or (command_shell and argument.casefold() in {"/c", "/k"})
        ):
            displayed.append(argument)
            hide_next = True
            # Shells may accept further options or -- before the actual body.
            hide_rest = powershell or command_shell or posix_command
        else:
            displayed.append(argument)
    for index, argument in enumerate(displayed):
        for secret in secrets:
            argument = argument.replace(secret, "[redacted]")
        displayed[index] = argument
    return json.dumps(displayed, ensure_ascii=False)


def _provenance_summary(evidence: Evidence) -> list[str]:
    """Render Markdown rows from recorded provenance, limiting displayed context to the supported fields."""
    from research_repo_tools.host_metadata import parse_host

    # Only standard recorded fields are presented. Never dump arbitrary consumer
    # context, inherited environment, gate stdout, or this renderer's host.
    secrets = tuple(
        sorted(
            {
                value
                for _, source in evidence.sources
                for key, value in _object(_load_json(dict(source.context)["environment"].encode("utf-8"), "environment"), "environment").items()
                if _CREDENTIAL.search(key) and isinstance(value, str) and value
            },
            key=lambda item: (-len(item), item),
        )
    )

    def text(value: object) -> str:
        result = "not recorded" if value is None else str(value)
        for secret in secrets:
            result = result.replace(secret, "[redacted]")
        # Tool stdout may contain multiple lines or controls; keep every table
        # cell on one physical line, with escaped text on each displayed line.
        result = "".join(char if char.isprintable() or char in "\r\n" else f"\\u{ord(char):04x}" for char in result)
        return "<br>".join(_markdown_text(line) for line in result.splitlines())

    lines = [
        "",
        "## Recorded measurement provenance",
        "",
        "These observations belong to the measured phases. Rerendering does not recapture the publisher's environment.",
    ]
    for phase, source in evidence.sources:
        context = dict(source.context)
        host = parse_host(context["host"].encode("utf-8"))
        environment = _object(_load_json(context["environment"].encode("utf-8"), "environment"), "environment")
        fields = [
            ("Release", context["release"]),
            ("Revision", source.revision),
            ("Measurement mode", context.get("mode")),
            ("Original source SHA-256", context["original-source-sha256"]),
            ("Measured source SHA-256", source.source_sha256),
            ("Measured harness SHA-256" if evidence.payload_schema == RUN_SCHEMA_V3 else "Common harness SHA-256", source.harness_sha256),
            ("Fingerprint schema", context["fingerprint-schema"]),
            ("OS", host.os),
            ("Architecture", host.architecture),
            ("CPU", host.cpu),
            ("Physical cores", host.physical_cores),
            ("Logical threads", host.logical_threads),
            ("Memory (bytes)", host.memory_bytes),
        ]
        lines.extend(["", f"### {phase.title()} phase", "", "| Field | Recorded value |", "| --- | --- |"])
        lines.extend(f"| {label} | {text(value)} |" for label, value in fields)
        if host.tools:
            lines.extend(f"| Tool: {text(name)} | {text(value)} |" for name, value in host.tools)
        else:
            lines.append("| Tools / toolchain | not recorded |")
        dependencies = [(key.removeprefix("dependency."), value) for key, value in source.context if key.startswith("dependency.")]
        if dependencies:
            lines.extend(f"| Dependency: {text(name)} | {text(value)} |" for name, value in dependencies)
        else:
            lines.append("| Dependency versions | not recorded |")
        lines.extend(
            [
                f"| Environment overrides (names only) | {text(', '.join(sorted(environment))) if environment else 'none declared; inherited values not recorded'} |",
                f"| Measurement command (argv) | {text(_recorded_command(context['command'], secrets))} |",
                f"| Independent correctness gate | {text(context['gate-status'])} |",
                f"| Gate command (argv) | {text(_recorded_command(context['gate-command'], secrets))} |",
            ]
        )
    return lines


def _render_run_v2(
    evidence: Evidence,
    *,
    title: str = "Benchmark timings",
    report_path: str | None = None,
    payload_path: str | None = None,
    manifest_path: str | None = None,
    split_trial_lines: Callable[[str], list[str]] = str.splitlines,
) -> bytes:
    """Frozen provenance presentation for validating renderer-2 histories."""
    _string(title, "report title")
    paths = (report_path, payload_path, manifest_path)
    if any(path is not None for path in paths) and not all(path is not None for path in paths):
        raise ValueError("report links require report, payload and manifest paths together")
    links = "Evidence links: publication paths not supplied."
    if report_path is not None and payload_path is not None and manifest_path is not None:
        for path in (report_path, payload_path, manifest_path):
            _publication_name(path)
        payload_link, manifest_link = (_relative_link(report_path, path) for path in (payload_path, manifest_path))
        links = f"Evidence: [run payload]({payload_link}) · [evidence envelope]({manifest_link})."
    if evidence.payload_schema == RUN_SCHEMA_V5:
        from research_repo_tools.scheduled_runs import render_scheduled_run

        return render_scheduled_run(evidence, title=title, links=links, identity=run_identity(evidence), split_trial_lines=split_trial_lines)
    if evidence.payload_schema in {RUN_SCHEMA_V4, RUN_SCHEMA_V6, RUN_SCHEMA_V7}:
        from research_repo_tools.suite_runs import render_suite_run

        return render_suite_run(evidence, title=title, links=links, identity=run_identity(evidence))
    timings = _render_run_v1(evidence, title=title).decode("utf-8").removesuffix("\n").split("\n")
    timings[4:4] = [links, ""]
    run = validate_run_evidence(evidence)
    assert not isinstance(run, ScheduledRun)
    if run.schema == RUN_SCHEMA_V3:
        reasons = ratio_incompatibilities(evidence)
        timings.extend(
            [
                "",
                f"Harness mode: {run.harness_mode}.",
                "",
                "Ratio eligibility: " + ("suppressed — " + _markdown_text("; ".join(reasons)) if reasons else "compatible recorded identities"),
            ]
        )
        phases = dict(run.phases)
        cases = {phase: {case.full_id: case for case in sample.cases} for phase, sample in run.phases}
        timings.extend(["", "## Complete phase inventory", "", "| Benchmark | Baseline | Current |", "| --- | --- | --- |"])
        for full_id in sorted(set(phases["baseline"].policy.expected) | set(phases["current"].policy.expected)):
            cells = []
            for phase in ("baseline", "current"):
                sample = phases[phase]
                case = cases[phase].get(full_id)
                cells.append("unavailable" if case is None else _format_estimate(case.estimate(sample.policy.statistics[0]), sample.policy.unit))
            timings.append(f"| {_markdown_text(full_id)} | " + " | ".join(cells) + " |")
    return ("<!-- research-repo-tools/run-report/v2 -->\n" + "\n".join([*timings, *_provenance_summary(evidence)]) + "\n").encode("utf-8")


def render_run(
    evidence: Evidence,
    *,
    title: str = "Benchmark timings",
    report_path: str | None = None,
    payload_path: str | None = None,
    manifest_path: str | None = None,
) -> bytes:
    """Render timings and recorded provenance with bounded source lines.

    Supply all three normalized root-relative paths to link the exact evidence
    files from the report's directory. No host, tool, environment or filesystem
    observations are captured. Missing locations are explicitly unlinked.
    Wide tables use HTML; old immutable reports keep their recorded renderer.
    """
    return _render_wrapped_report(evidence, renderer=4, title=title, report_path=report_path, payload_path=payload_path, manifest_path=manifest_path)


def _render_wrapped_report(
    evidence: Evidence,
    *,
    renderer: Literal[3, 4],
    title: str = "Benchmark timings",
    report_path: str | None,
    payload_path: str | None,
    manifest_path: str | None,
) -> bytes:
    """Replay renderer 3's Unicode line splitting or preserve physical lines in renderer 4."""
    from research_repo_tools.markdown import _generated_report_layout, _GeneratedLinks, _wrapped_html_element
    from research_repo_tools.postprocess_changelog import MAX_LINE_WIDTH
    from research_repo_tools.text_lines import _physical_lines

    split_lines = str.splitlines if renderer == 3 else _physical_lines
    report = _render_run_v2(
        evidence, title=title, report_path=report_path, payload_path=payload_path, manifest_path=manifest_path, split_trial_lines=split_lines
    ).decode("utf-8")
    lines = split_lines(report)
    lines[0] = f"<!-- research-repo-tools/run-report/v{renderer} -->"
    if renderer == 4 and len(lines[1]) > MAX_LINE_WIDTH:
        # A physical newline ends an ATX heading. Wrap inside HTML comments instead.
        lines[1] = _wrapped_html_element(lines[1].removeprefix("# "), "h1")
    links = _GeneratedLinks(report)
    if report_path is not None and payload_path is not None and manifest_path is not None:
        payload_link, manifest_link = (_relative_link(report_path, path) for path in (payload_path, manifest_path))
        lines[5] = "Evidence: " + links.render("run payload", payload_link) + " · " + links.render("evidence envelope", manifest_link) + "."
    return (_generated_report_layout(split_lines("\n".join(lines))) + links.definitions()).encode("utf-8")
