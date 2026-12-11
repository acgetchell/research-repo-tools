"""Validated Criterion timing estimates and deterministic comparison data."""

import csv
import html
import io
import math
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from research_repo_tools.evidence import _load_json, _object, _string, deterministic_json

__all__ = [
    "COMPARISON_SCHEMA",
    "SAMPLE_SCHEMA",
    "Comparison",
    "ComparisonSet",
    "ConfidenceInterval",
    "Estimate",
    "Sample",
    "Statistic",
    "Unit",
    "collect_sample",
    "compare_samples",
    "parse_comparison",
    "parse_estimate",
    "parse_sample",
    "read_estimate",
    "render_comparison",
    "serialize_comparison",
    "serialize_comparison_csv",
    "serialize_sample",
]

type Statistic = Literal["mean", "median"]
type Unit = Literal["ns", "us", "ms", "s"]
COMPARISON_SCHEMA = "research-repo-tools/criterion-comparison/v1"
SAMPLE_SCHEMA = "research-repo-tools/criterion-sample/v1"


def _positive(value: object, context: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{context} must be a finite positive number")
    try:
        result = float(value)
    except OverflowError as error:
        raise ValueError(f"{context} is outside the finite floating-point range") from error
    if not math.isfinite(result) or result <= 0:
        raise ValueError(f"{context} must be a finite positive number")
    return result


def _statistic(value: object) -> Statistic:
    if value == "mean":
        return "mean"
    if value == "median":
        return "median"
    raise ValueError(f"unsupported Criterion statistic: {value!r}")


def _unit(value: object) -> Unit:
    match value:
        case "ns":
            return "ns"
        case "us":
            return "us"
        case "ms":
            return "ms"
        case "s":
            return "s"
        case _:
            raise ValueError(f"unsupported Criterion timing unit: {value!r}")


@dataclass(frozen=True, slots=True)
class ConfidenceInterval:
    """Complete positive ordered bounds with an optional recorded confidence level."""

    lower: float
    upper: float
    confidence_level: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "lower", _positive(self.lower, "lower"))
        object.__setattr__(self, "upper", _positive(self.upper, "upper"))
        if self.lower > self.upper:
            raise ValueError("confidence interval lower bound exceeds upper bound")
        if self.confidence_level is not None:
            level = _positive(self.confidence_level, "confidence_level")
            if level >= 1:
                raise ValueError("confidence_level must lie strictly between zero and one")
            object.__setattr__(self, "confidence_level", level)


@dataclass(frozen=True, slots=True)
class Estimate:
    """A positive point with either no interval or a complete ConfidenceInterval.

    Units belong to Sample. Bootstrap intervals need not contain the point.
    No significance or confidence interval for a ratio is inferred here.
    Bounds/confidence properties expose nullable values for flat table columns.
    """

    point: float
    interval: ConfidenceInterval | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "point", _positive(self.point, "point"))
        if self.interval is not None and not isinstance(self.interval, ConfidenceInterval):
            raise TypeError("estimate interval must be a ConfidenceInterval or None")

    @property
    def lower(self) -> float | None:
        """Return the lower interval bound, or None when the estimate has no interval."""
        return None if self.interval is None else self.interval.lower

    @property
    def upper(self) -> float | None:
        """Return the upper interval bound, or None when the estimate has no interval."""
        return None if self.interval is None else self.interval.upper

    @property
    def confidence_level(self) -> float | None:
        """Return the interval's confidence level, or None when no interval was retained."""
        return None if self.interval is None else self.interval.confidence_level


def _parse_interval(lower: object, upper: object, confidence_level: object) -> ConfidenceInterval | None:
    """Parse the nullable columns used by retained samples and legacy CSV."""
    if lower is None and upper is None:
        if confidence_level is not None:
            raise ValueError("confidence_level requires an interval")
        return None
    if lower is None or upper is None:
        raise ValueError("confidence interval requires both bounds")
    return ConfidenceInterval(
        _positive(lower, "lower"), _positive(upper, "upper"), None if confidence_level is None else _positive(confidence_level, "confidence_level")
    )


@dataclass(frozen=True, slots=True)
class Sample:
    """Unique, sorted benchmark estimates with explicit statistic and timing unit."""

    estimates: tuple[tuple[str, Estimate], ...]
    statistic: Statistic = "median"
    unit: Unit = "ns"

    def __post_init__(self) -> None:
        _statistic(self.statistic)
        _unit(self.unit)
        estimates = tuple((name, estimate) for name, estimate in self.estimates)
        for name, estimate in estimates:
            _string(name, "benchmark name")
            if not isinstance(estimate, Estimate):
                raise TypeError(f"benchmark {name!r} requires an Estimate")
        if len(dict(estimates)) != len(estimates):
            raise ValueError("benchmark names must be unique")
        object.__setattr__(self, "estimates", tuple(sorted(estimates)))


@dataclass(frozen=True, slots=True)
class Comparison:
    """Paired timings; ratios are descriptive and do not establish significance."""

    benchmark: str
    baseline: Estimate
    current: Estimate

    def __post_init__(self) -> None:
        _string(self.benchmark, "benchmark name")
        if not isinstance(self.baseline, Estimate) or not isinstance(self.current, Estimate):
            raise TypeError("comparison requires Estimate instances")
        _positive(self.speedup, "baseline/current ratio")
        _positive(self.current.point / self.baseline.point, "current/baseline ratio")
        if not math.isfinite(self.percent_reduction):
            raise ValueError("percent reduction exceeds the finite floating-point range")

    @property
    def speedup(self) -> float:
        """Baseline/current timing; values greater than one mean less current time."""
        return self.baseline.point / self.current.point

    @property
    def percent_reduction(self) -> float:
        """100 * (baseline - current) / baseline; positive means less current time."""
        return ((self.baseline.point - self.current.point) / self.baseline.point) * 100.0


@dataclass(frozen=True, slots=True)
class ComparisonSet:
    """Two samples and their derived coverage; absent benchmarks are preserved."""

    baseline: Sample
    current: Sample

    def __post_init__(self) -> None:
        if not isinstance(self.baseline, Sample) or not isinstance(self.current, Sample):
            raise TypeError("comparison set requires Sample instances")
        if (self.baseline.statistic, self.baseline.unit) != (self.current.statistic, self.current.unit):
            raise ValueError("comparison samples must use the same statistic and unit")
        # Validate derived arithmetic before a consumer can publish the samples.
        _ = self.comparisons

    @property
    def comparisons(self) -> tuple[Comparison, ...]:
        """Pair workloads present on both sides in workload ID order."""
        baseline, current = dict(self.baseline.estimates), dict(self.current.estimates)
        return tuple(Comparison(name, baseline[name], current[name]) for name in sorted(baseline.keys() & current.keys()))

    @property
    def missing_baseline(self) -> tuple[str, ...]:
        """Return the sorted workload IDs found only in the current run."""
        return tuple(sorted(dict(self.current.estimates).keys() - dict(self.baseline.estimates).keys()))

    @property
    def missing_current(self) -> tuple[str, ...]:
        """Return the sorted workload IDs found only in the baseline run."""
        return tuple(sorted(dict(self.baseline.estimates).keys() - dict(self.current.estimates).keys()))


def compare_samples(baseline: Sample, current: Sample) -> ComparisonSet:
    """Pair all common names and preserve added/missing rows, including empty sets."""
    return ComparisonSet(baseline, current)


def parse_estimate(payload: bytes, *, statistic: Statistic = "median") -> Estimate:
    """Parse Criterion estimates.json bytes. Ignore other Criterion statistics.

    Missing/null intervals are allowed; present intervals must be complete.
    Unknown Criterion fields are allowed for read compatibility. Units cannot
    be inferred from this file; supply the measurement unit when making a Sample.
    """
    statistic = _statistic(statistic)
    document = _object(_load_json(payload, "Criterion estimates"), "Criterion estimates")
    data = _object(document.get(statistic), f"Criterion {statistic}")
    point = _positive(data.get("point_estimate"), f"{statistic}.point_estimate")
    if data.get("confidence_interval") is None:
        return Estimate(point)
    interval = _object(data["confidence_interval"], f"{statistic}.confidence_interval")
    level = interval.get("confidence_level")
    return Estimate(
        point,
        ConfidenceInterval(
            _positive(interval.get("lower_bound"), "lower_bound"),
            _positive(interval.get("upper_bound"), "upper_bound"),
            None if level is None else _positive(level, "confidence_level"),
        ),
    )


def read_estimate(path: Path, *, statistic: Statistic = "median") -> Estimate:
    """Parse one file, adding its path to validation errors."""
    try:
        return parse_estimate(path.read_bytes(), statistic=statistic)
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error


def collect_sample(criterion_dir: Path, sample: str, *, statistic: Statistic = "median", unit: Unit = "ns") -> Sample:
    """Read benchmark/SAMPLE/estimates.json below an existing Criterion directory.

    SAMPLE is one directory component. Benchmark IDs are relative POSIX paths.
    Reject symlinks and junctions instead of following data outside the sample tree.
    An existing directory with no matching estimates is an explicit empty sample.
    """
    _string(sample, "sample name")
    if sample in {".", ".."} or any(char in sample for char in "/\\:"):
        raise ValueError("sample must be a single directory component")
    if criterion_dir.is_symlink() or criterion_dir.is_junction():
        raise ValueError(f"Criterion tree contains a symlink or junction: {criterion_dir}")
    if not criterion_dir.is_dir():
        raise FileNotFoundError(f"Criterion directory does not exist: {criterion_dir}")
    estimates = []

    def walk_error(error: OSError) -> None:
        raise error

    for directory, directories, files in criterion_dir.walk(on_error=walk_error):
        for name in (*directories, *files):
            if (directory / name).is_symlink() or (directory / name).is_junction():
                raise ValueError(f"Criterion tree contains a symlink or junction: {directory / name}")
        if directory.name == sample and "estimates.json" in files:
            benchmark = directory.parent.relative_to(criterion_dir).as_posix()
            if benchmark == ".":
                raise ValueError(f"Criterion estimate has no benchmark directory: {directory}")
            estimates.append((benchmark, read_estimate(directory / "estimates.json", statistic=statistic)))
    return Sample(tuple(estimates), statistic, unit)


def _sample_document(sample: Sample) -> list[dict[str, object]]:
    return [
        {"benchmark": name, "point": estimate.point, "lower": estimate.lower, "upper": estimate.upper, "confidence_level": estimate.confidence_level}
        for name, estimate in sample.estimates
    ]


def serialize_sample(sample: Sample) -> bytes:
    """Serialize one complete timing sample for a release baseline asset."""
    return deterministic_json({"schema": SAMPLE_SCHEMA, "statistic": sample.statistic, "unit": sample.unit, "estimates": _sample_document(sample)})


def _parse_sample(raw: object, statistic: Statistic, unit: Unit) -> Sample:
    if not isinstance(raw, list):
        raise ValueError("comparison sample must be an array")
    rows = []
    for value in raw:
        row = _object(value, "comparison row", {"benchmark", "point", "lower", "upper", "confidence_level"})
        rows.append(
            (
                _string(row["benchmark"], "benchmark"),
                Estimate(
                    _positive(row["point"], "point"),
                    _parse_interval(row["lower"], row["upper"], row["confidence_level"]),
                ),
            )
        )
    return Sample(tuple(rows), statistic, unit)


def parse_sample(payload: bytes) -> Sample:
    """Parse a shared sample; reject unknown fields, schemas and duplicate rows."""
    document = _object(_load_json(payload, "Criterion sample"), "Criterion sample", {"schema", "statistic", "unit", "estimates"})
    if document["schema"] != SAMPLE_SCHEMA:
        raise ValueError(f"unsupported sample schema: {document['schema']!r}")
    return _parse_sample(document["estimates"], _statistic(document["statistic"]), _unit(document["unit"]))


def serialize_comparison(comparison: ComparisonSet) -> bytes:
    """Serialize both full samples deterministically; ratios/coverage are derived."""

    return deterministic_json(
        {
            "schema": COMPARISON_SCHEMA,
            "statistic": comparison.baseline.statistic,
            "unit": comparison.baseline.unit,
            "baseline": _sample_document(comparison.baseline),
            "current": _sample_document(comparison.current),
        }
    )


def parse_comparison(payload: bytes) -> ComparisonSet:
    """Read the versioned comparison format and reject malformed or duplicate rows."""
    document = _object(_load_json(payload, "Criterion comparison"), "Criterion comparison", {"schema", "statistic", "unit", "baseline", "current"})
    if document["schema"] != COMPARISON_SCHEMA:
        raise ValueError(f"unsupported comparison schema: {document['schema']!r}")
    statistic, unit = _statistic(document["statistic"]), _unit(document["unit"])

    return compare_samples(_parse_sample(document["baseline"], statistic, unit), _parse_sample(document["current"], statistic, unit))


def serialize_comparison_csv(comparison: ComparisonSet) -> bytes:
    """Export full inventories and recorded marginal bounds for analysis.

    CSV is a derived view; the JSON payload and envelope remain the retained
    evidence. Units and statistic are explicit columns, and absent values stay
    empty rather than becoming zero. No ratio interval or significance is added.
    """
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    parts = ("point", "lower", "upper", "confidence_level")
    writer.writerow(["schema", "statistic", "unit", "benchmark", "coverage", *(f"{side}_{part}" for side in ("baseline", "current") for part in parts)])
    baseline, current = dict(comparison.baseline.estimates), dict(comparison.current.estimates)
    for name in sorted(baseline.keys() | current.keys()):
        coverage = "common" if name in baseline and name in current else "added" if name in current else "missing"
        estimates = [baseline.get(name), current.get(name)]
        values = [None if estimate is None else getattr(estimate, part) for estimate in estimates for part in parts]
        writer.writerow([COMPARISON_SCHEMA, comparison.baseline.statistic, comparison.baseline.unit, name, coverage, *values])
    return output.getvalue().encode("utf-8")


def _markdown_text(value: str) -> str:
    escaped = html.escape(value)
    for char in "|`\\*[]_":
        escaped = escaped.replace(char, f"&#{ord(char)};")
    return escaped


def _number_labels(values: Iterable[float]) -> dict[float, str]:
    """Use compact labels unless they would merge distinct observations."""
    labels = {value: f"{value:.6g}" for value in values}
    if len(set(labels.values())) != len(labels):
        return {value: repr(value) for value in labels}
    return labels


def _format_estimate(
    estimate: Estimate | None, unit: Unit, *, interval_separator: str = " ", include_unit: bool = True, include_confidence: bool = True
) -> str:
    if estimate is None:
        return "—"
    interval = estimate.interval
    labels = _number_labels((estimate.point,) if interval is None else (estimate.point, interval.lower, interval.upper))
    point = labels[estimate.point] + (f" {unit}" if include_unit else "")
    if interval is not None:
        point += f"{interval_separator}[{labels[interval.lower]}, {labels[interval.upper]}]"
        if include_confidence and interval.confidence_level is not None:
            point += f" ({interval.confidence_level} confidence)"
    return point


def render_comparison(comparison: ComparisonSet) -> str:
    """Render retained timing data without measuring or consulting live source.

    Keep domain-specific labels, acceptance thresholds, significance, and
    scientific narrative in the consumer's renderer.
    """

    lines = [
        "# Criterion timing comparison",
        "",
        f"Statistic: {comparison.baseline.statistic}. Unit: {comparison.baseline.unit}.",
        "",
        "Ratios describe timings; they do not establish statistical significance or scientific acceptance.",
        "",
        "| Benchmark | Coverage | Baseline | Current | Baseline/current | Time reduction (%) |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    baseline, current = dict(comparison.baseline.estimates), dict(comparison.current.estimates)
    pairs = {row.benchmark: row for row in comparison.comparisons}
    for name in sorted(baseline.keys() | current.keys()):
        row = pairs.get(name)
        coverage = "common" if row is not None else "added" if name in current else "missing"
        ratio, reduction = (f"{row.speedup:.6g}", f"{row.percent_reduction:.6g}") if row is not None else ("—", "—")
        lines.append(
            f"| {_markdown_text(name)} | {coverage} | {_format_estimate(baseline.get(name), comparison.baseline.unit)} | {_format_estimate(current.get(name), comparison.baseline.unit)} | {ratio} | {reduction} |"
        )
    if not baseline and not current:
        lines.extend(["", "No benchmark estimates."])
    return "\n".join(lines) + "\n"
