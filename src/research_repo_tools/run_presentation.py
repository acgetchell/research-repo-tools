"""Configured views of complete evidence, with original phase attribution."""

import csv
import html
import io
import math
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from research_repo_tools.complete_runs import CompleteRun, RunSeries, _ratio_incompatibilities, _run_digest, validate_run_evidence
from research_repo_tools.criterion import (
    Comparison,
    ComparisonSet,
    Estimate,
    Sample,
    Statistic,
    Unit,
    _format_estimate,
    _markdown_text,
    _number_labels,
    _statistic,
    _unit,
)
from research_repo_tools.evidence import Evidence, Provenance, _string, _string_pairs, serialize_evidence
from research_repo_tools.publication import TableLayout, _render_ratio_svg
from research_repo_tools.suite_runs import SeriesView, SuiteRun, comparison_for_run, history_notes

__all__ = [
    "CoordinatePlot",
    "RunLayout",
    "RunRow",
    "RunTableStyle",
    "SeriesSelection",
    "render_coordinate_svg",
    "render_run_ratios",
    "render_run_table",
    "serialize_run_csv",
]


def _unique(values: tuple[str, ...], context: str) -> None:
    if not values or len(set(values)) != len(values):
        raise ValueError(f"{context} must be nonempty and unique")


def _coordinate(value: object) -> int | float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("coordinate must be a finite number")
    try:
        finite = math.isfinite(value)
    except OverflowError as error:
        raise ValueError("coordinate must be a finite number") from error
    if not finite:
        raise ValueError("coordinate must be a finite number")
    return value


@dataclass(frozen=True, slots=True)
class RunRow:
    """Ordered presentation row; optional numeric workload coordinate."""

    key: str
    label: str
    coordinate: int | float | None = None

    def __post_init__(self) -> None:
        _string(self.key, "row key")
        _string(self.label, "row label")
        if self.coordinate is not None:
            _coordinate(self.coordinate)


@dataclass(frozen=True, slots=True)
class _VerifiedCrate:
    dependency: str
    source: Provenance
    commit: str
    checksum: str


@dataclass(frozen=True, slots=True)
class SeriesSelection:
    """Named retained series, display label and (row key, full ID) mappings.

    Mappings may rename rows, but must select IDs belonging to the named view.
    The original phase is taken only from evidence. Set dependency to the
    recorded package name for a peer. Its label alone never implies provenance.
    """

    name: str
    label: str
    rows: tuple[tuple[str, str], ...]
    dependency: str | None = field(default=None, kw_only=True)
    _crate: _VerifiedCrate | None = field(default=None, kw_only=True, repr=False)

    def __post_init__(self) -> None:
        _string(self.name, "series name")
        _string(self.label, "series label")
        if self.dependency is not None:
            _string(self.dependency, "dependency name")
        rows = _string_pairs(self.rows, "row key", "benchmark")
        _unique(tuple(key for key, _ in rows), "series row keys")
        _unique(tuple(full_id for _, full_id in rows), "series benchmark mappings")
        object.__setattr__(self, "rows", rows)


@dataclass(frozen=True, slots=True)
class RunLayout:
    """Explicit series/row order, recorded statistic/unit and missing-cell policy.

    ``missing='unavailable'`` renders missing mappings explicitly. A mapped ID
    that is unmeasured or outside its named series always fails. Comparisons are
    ordered (numerator series, denominator series) pairs of point timings.
    """

    series: tuple[SeriesSelection, ...]
    rows: tuple[RunRow, ...]
    statistic: Statistic
    unit: Unit
    missing: Literal["error", "unavailable"] = "error"
    comparisons: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        series, rows = tuple(self.series), tuple(self.rows)
        if any(not isinstance(item, SeriesSelection) for item in series) or any(not isinstance(row, RunRow) for row in rows):  # ty: ignore[redundant-condition-strict]  Protect untyped callers.
            raise TypeError("run layout requires SeriesSelection and RunRow instances")
        _unique(tuple(item.name for item in series), "selected series")
        _unique(tuple(item.label for item in series), "series labels")
        _unique(tuple(row.key for row in rows), "row keys")
        _statistic(self.statistic)
        _unit(self.unit)
        if self.missing not in {"error", "unavailable"}:
            raise ValueError("missing must be error or unavailable")
        keys = {row.key for row in rows}
        for item in series:
            mapped = set(dict(item.rows))
            if mapped - keys or (self.missing == "error" and mapped != keys):
                raise ValueError("series mappings must select declared rows; missing rows require unavailable policy")
        pairs = _string_pairs(self.comparisons, "numerator", "denominator")
        names = {item.name for item in series}
        if len(set(pairs)) != len(pairs) or any(a == b or {a, b} - names for a, b in pairs):
            raise ValueError("comparisons require unique pairs of distinct selected series")
        object.__setattr__(self, "series", series)
        object.__setattr__(self, "rows", rows)
        object.__setattr__(self, "comparisons", pairs)


def _series_source(evidence: Evidence, run: CompleteRun | SuiteRun, view: RunSeries | SeriesView) -> tuple[str, Provenance]:
    """Resolve the unique owning observation even when a presentation row is absent."""
    if isinstance(run, SuiteRun) and view.rows:
        suite, _, source = run.observation(view.phase, view.rows[0][1])
        return suite, source
    return "", dict(evidence.sources)[view.phase]


@dataclass(frozen=True, slots=True)
class _Origin:
    item: SeriesSelection
    phase: str
    suite: str
    source: Provenance

    def __post_init__(self) -> None:
        crate = self.item._crate
        if crate and (crate.dependency != self.item.dependency or crate.source != self.source):
            raise ValueError("supplemental package belongs to a different observation")
        if self.item.dependency is not None:
            _string(dict(self.source.context).get("dependency." + self.item.dependency), "recorded dependency version")

    def attribution(self, *, compact: bool = False, include_phase: bool = True) -> str:
        if self.item.dependency is None:
            return _measurement(self.phase, self.source, compact=compact)
        crate = self.item._crate
        phase = f"{self.phase} phase, " if include_phase else ""
        if crate is None:
            return phase + ("dependency version only" if compact else "packaged commit and crate archive SHA-256 unavailable")
        if compact:
            return f"packaged Git commit {crate.commit[:12]}"
        return f"{phase}packaged Git commit {crate.commit} and crate archive SHA-256 {crate.checksum} (supplemental metadata)"


def _select(evidence: Evidence, layout: RunLayout) -> tuple[CompleteRun | SuiteRun, dict[str, dict[str, Estimate]], dict[str, _Origin]]:
    run = validate_run_evidence(evidence)
    if not isinstance(run, (CompleteRun, SuiteRun)):
        raise ValueError("select an explicit trial before table/plot/CSV presentation")
    phases, views = dict(run.phases), {item.name: item for item in run.series}
    policy = phases["current"].policy
    if layout.unit != policy.unit or layout.statistic not in policy.statistics:
        raise ValueError("selected statistic/unit must match the recorded measurement policy")
    selected = {}
    origins = {}
    for item in layout.series:
        if item.name not in views:
            raise ValueError(f"unknown retained series: {item.name}")
        view = views[item.name]
        origins[item.name] = _Origin(item, view.phase, *_series_source(evidence, run, view))
        allowed = set(dict(view.rows).values())
        cases = {case.full_id: case for case in phases[view.phase].cases}
        if any(full_id not in allowed for _, full_id in item.rows):
            raise ValueError(f"mapping is outside the retained series: {item.name}")
        selected[item.name] = {key: cases[full_id].estimate(layout.statistic) for key, full_id in item.rows}
    return run, selected, origins


def _comparison_cases(origins: dict[str, _Origin]) -> dict[str, dict[str, tuple[str, str]]]:
    """Index suite comparisons by display row while retaining the original phase and workload ID."""
    return {name: {key: (origin.phase, full_id) for key, full_id in origin.item.rows} for name, origin in origins.items()}


def _measurement(phase: str, source: Provenance, *, compact: bool = False) -> str:
    context = dict(source.context)
    attribution = f"{phase} phase, {context['release']}"
    if context.get("mode") == "working-tree":
        if compact:
            return f"{attribution} working tree based on {source.revision[:12]}"
        return f"{attribution} working-tree snapshot based on commit {source.revision}; measured source SHA-256 {source.source_sha256}"
    return f"{attribution}, revision {source.revision}"


def _provenance_lines(origins: dict[str, _Origin]) -> list[str]:
    groups: dict[tuple[str, Provenance], list[_Origin]] = {}
    for origin in origins.values():
        groups.setdefault((origin.phase, origin.source), []).append(origin)
    lines = []
    for (phase, source), members in groups.items():
        repository = dict(source.context).get("repository")
        projects = [origin.item.label for origin in members if origin.item.dependency is None]
        label = ", ".join(projects) or "Measured repository"
        if repository is not None:
            label += f" ({repository})"
        lines.append(f"- {_markdown_text(label)}: {_markdown_text(_measurement(phase, source))}.")
        for origin in members:
            if origin.item.dependency is not None:
                lines.append(f"  - {_markdown_text(origin.item.label)}: {_markdown_text(origin.attribution(include_phase=False))}.")
    return lines


def _coverage(run: CompleteRun | SuiteRun, layout: RunLayout, origins: dict[str, _Origin], row_heading: str) -> str:
    # Each selected trial has its own run identity. Within it, overlapping
    # series may refer to the same measurement, even under different row keys.
    counts = (
        {(suite, phase): len(sample.cases) for suite, phase, sample, _ in run.observations}
        if isinstance(run, SuiteRun)
        else {("", phase): len(sample.cases) for phase, sample in run.phases}
    )
    scopes = {(origin.suite, origin.phase) for origin in origins.values()}
    total = sum(counts.values())
    inventory = sum(counts.get(scope, 0) for scope in scopes) if isinstance(run, SuiteRun) else total
    shown = len({(origin.suite, origin.phase, case) for origin in origins.values() for _, case in origin.item.rows})
    missing = sum(len(layout.rows) - len(item.rows) for item in layout.series)
    suites = {suite for suite, _ in scopes}
    suite = next(iter(suites)) if len(suites) == 1 else ""
    subject = f"{_markdown_text(suite)} " if suite else ""
    subject += "measurement" if inventory == 1 else "measurements"
    if inventory != total:
        if suite and len(scopes) == 1:
            subject += f" in the {next(iter(scopes))[1]} phase"
        elif not suite:
            subject += " in the selected suites and phases"
    if shown == inventory and not missing:
        axis = "dimension" if row_heading.casefold() == "dimension" else "row"
        rows = f"{len(layout.rows)} {axis}{'s' if len(layout.rows) != 1 else ''}"
        libraries = {item.dependency for item in layout.series}
        columns = f"{len(layout.series)} series"
        if len(libraries) == len(layout.series) and len(libraries) > 1 and len(scopes) == 1 and suite:
            columns = f"{len(libraries)} libraries"
        summary = f"All {shown:,} {subject} are shown across {rows} and {columns}." if shown > 1 else f"The single {subject} is shown."
    else:
        summary = f"{shown:,} of {inventory:,} {subject} shown ({inventory - shown:,} omitted)."
        if missing:
            summary += f" {missing:,} unavailable cell{'s' if missing != 1 else ''}."
    if inventory != total:
        summary += f" The full release suite contains {total:,} measurements."
    return summary


@dataclass(frozen=True, slots=True, kw_only=True)
class RunTableStyle:
    """Markdown presentation only; selection and arithmetic belong to RunLayout.

    Headings follow the order of ``layout.comparisons`` and must name every
    comparison when supplied. Empty heading tuples use the series labels.
    ``timing_legend`` moves timing units and the recorded confidence level into
    the caption. Complete-run validation rejects differing confidence levels.
    """

    row_heading: str = "Case"
    intervals: Literal["inline", "below"] = "inline"
    timing_legend: bool = False
    comparison_columns: tuple[Literal["ratio", "reduction"], ...] = ("ratio", "reduction")
    ratio_headings: tuple[str, ...] = ()
    reduction_headings: tuple[str, ...] = ()
    ratio_suffix: str = ""

    def __post_init__(self) -> None:
        _string(self.row_heading, "row heading")
        if self.intervals not in ("inline", "below"):
            raise ValueError("intervals must be inline or below")
        if type(self.timing_legend) is not bool:
            raise ValueError("timing_legend must be a boolean")
        columns = tuple(self.comparison_columns)
        if any(column not in ("ratio", "reduction") for column in columns) or len(set(columns)) != len(columns):
            raise ValueError("comparison columns must be unique ratio/reduction selections")
        object.__setattr__(self, "comparison_columns", columns)
        for name in ("ratio_headings", "reduction_headings"):
            if isinstance(getattr(self, name), str):
                raise ValueError(f"{name} must be a sequence of headings")
            object.__setattr__(self, name, tuple(_string(value, name) for value in getattr(self, name)))
        # Empty suffixes are deliberate; validate the rest as ordinary labels.
        if self.ratio_suffix != "":
            _string(self.ratio_suffix, "ratio suffix")


def render_run_table(evidence: Evidence, layout: RunLayout, *, style: RunTableStyle | None = None) -> str:
    """Render timings and the selected point comparisons.

    Style controls only Markdown. Recorded estimates, CSV, plots and retained
    evidence are unchanged. Custom comparison headings retain explicit series
    numerator/denominator attribution below the table.
    """
    if style is None:
        style = RunTableStyle()
    if not isinstance(style, RunTableStyle):
        raise TypeError("style must be a RunTableStyle")
    for headings in (style.ratio_headings, style.reduction_headings):
        if headings and len(headings) != len(layout.comparisons):
            raise ValueError("comparison headings must match the number of layout comparisons")
    run, selected, origins = _select(evidence, layout)
    comparisons = layout.comparisons if style.comparison_columns else ()
    reasons = () if not comparisons or isinstance(run, SuiteRun) else _ratio_incompatibilities(evidence, run)
    cases = _comparison_cases(origins) if comparisons and isinstance(run, SuiteRun) else {}
    labels = {item.name: item.label for item in layout.series}
    caption = f"Run: `{_run_digest(*serialize_evidence(evidence))}`. Statistic: {layout.statistic}. Unit: {layout.unit}."
    if style.timing_legend:
        # Whole-run validation above guarantees matching, complete intervals.
        confidence_level = dict(run.phases)["current"].policy.confidence_level
        # Shift the exact decimal digits without using the caller's precision,
        # exponent limits or traps. Only fractional trailing zeros are removable.
        sign, digits, exponent = Decimal(str(confidence_level)).as_tuple()
        assert isinstance(exponent, int)  # Complete evidence guarantees a finite level.
        percentage = format(Decimal((sign, digits, exponent + 2)), "f")
        if "." in percentage:
            percentage = percentage.rstrip("0").rstrip(".")
        caption += f" Confidence level: {percentage}%."
    lines = [caption, ""]
    if isinstance(run, SuiteRun):
        if run.comparison_skipped:
            lines.extend(["Historical comparison was not requested.", ""])
        if notes := history_notes(run):
            lines.extend([*notes, "", "Measured series", ""])
    lines.extend(_provenance_lines(origins))
    headers = [_markdown_text(style.row_heading), *(_markdown_text(item.label) for item in layout.series)]
    meanings = []
    for index, (a, b) in enumerate(comparisons):
        for column in style.comparison_columns:
            headings = style.ratio_headings if column == "ratio" else style.reduction_headings
            default = f"{labels[a]} / {labels[b]}" if column == "ratio" else f"{labels[a]} → {labels[b]} time reduction (%)"
            heading = headings[index] if headings else default
            headers.append(_markdown_text(heading))
            if headings:
                meanings.append(f"- {_markdown_text(heading)}: {column}; numerator = {_markdown_text(labels[a])}; denominator = {_markdown_text(labels[b])}.")
    lines.extend(["", "| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"])
    ratio_notes: set[str] = set()
    for row in layout.rows:
        cells = [_markdown_text(row.label)]
        for item in layout.series:
            estimate = selected[item.name].get(row.key)
            cells.append(
                _format_estimate(
                    estimate,
                    layout.unit,
                    interval_separator="<br>" if style.intervals == "below" else " ",
                    include_unit=not style.timing_legend,
                    include_confidence=not style.timing_legend,
                )
                if estimate is not None
                else "unavailable"
            )
        for a, b in comparisons:
            first, second = selected[a].get(row.key), selected[b].get(row.key)
            row_reasons = ()
            if isinstance(run, SuiteRun) and first is not None and second is not None:
                row_reasons = comparison_for_run(run, cases[a][row.key], cases[b][row.key])
                ratio_notes.update(row_reasons)
            if first is None or second is None or row_reasons or (reasons and origins[a].phase != origins[b].phase):
                cells.extend("unavailable" for _ in style.comparison_columns)
            else:
                pair = Comparison(row.key, first, second)
                cells.extend(
                    f"{pair.speedup:.6g}{_markdown_text(style.ratio_suffix)}" if column == "ratio" else f"{pair.percent_reduction:.6g}"
                    for column in style.comparison_columns
                )
        lines.append("| " + " | ".join(cells) + " |")
    columns = style.comparison_columns if comparisons else ()
    note = "Brackets show the recorded marginal timing intervals."
    if columns:
        metrics = "Ratios and time reductions" if len(columns) == 2 else "Ratios" if "ratio" in columns else "Time reductions"
        note += f" {metrics} are point estimates without comparison intervals or significance claims."
    lines.extend(["", note])
    if "ratio" in columns:
        lines.append("Ratio is numerator time / denominator time. Greater than one means less denominator time.")
    if "reduction" in columns:
        lines.append("Time reduction is 100 × (numerator − denominator) / numerator. Positive means less denominator time.")
    suppressed = "ratios" if "ratio" in columns else "time reductions"
    if reasons:
        lines.extend(["", f"Cross-phase {suppressed} suppressed: " + _markdown_text("; ".join(reasons))])
    if ratio_notes:
        lines.extend(["", f"Selected {suppressed} suppressed: " + _markdown_text("; ".join(sorted(ratio_notes)))])
    lines.extend(meanings)
    lines.extend(["", _coverage(run, layout, origins, style.row_heading)])
    return "\n".join(lines) + "\n"


def serialize_run_csv(evidence: Evidence, layout: RunLayout) -> bytes:
    """UTF-8/LF long-form CSV; unavailable cells retain series/phase/run identity."""
    _, selected, origins = _select(evidence, layout)
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(
        [
            "run_id",
            "series",
            "label",
            "phase",
            "revision",
            "release",
            "source_sha256",
            "harness_sha256",
            "row",
            "row_label",
            "coordinate",
            "benchmark",
            "statistic",
            "unit",
            "status",
            "point",
            "lower",
            "upper",
            "confidence_level",
            "source_kind",
            "dependency",
            "version",
        ]
    )
    identity = _run_digest(*serialize_evidence(evidence))
    for item in layout.series:
        origin = origins[item.name]
        context = dict(origin.source.context)
        release = context["release"]
        dependency = item.dependency
        version = context["dependency." + dependency] if dependency is not None else release
        crate = item._crate
        benchmarks = dict(item.rows)
        for row in layout.rows:
            estimate = selected[item.name].get(row.key)
            source = origin.source if estimate is not None or dependency is not None else dict(evidence.sources)[origin.phase]
            revision, digest = source.revision, source.source_sha256
            kind = context.get("mode", "repository")
            if dependency is not None:
                revision, digest = (crate.commit, crate.checksum) if crate else (None, None)
                kind = "crate-archive" if crate else "version-only"
            writer.writerow(
                [
                    identity,
                    item.name,
                    item.label,
                    origin.phase,
                    revision,
                    release,
                    digest,
                    source.harness_sha256,
                    row.key,
                    row.label,
                    row.coordinate,
                    benchmarks.get(row.key),
                    layout.statistic,
                    layout.unit,
                    "available" if estimate is not None else "unavailable",
                    *(getattr(estimate, field) if estimate is not None else None for field in ("point", "lower", "upper", "confidence_level")),
                    kind,
                    dependency,
                    version,
                ]
            )
    return output.getvalue().encode("utf-8")


@dataclass(frozen=True, slots=True)
class CoordinatePlot:
    """Axis labels/scales for one deterministic dependency-free coordinate plot."""

    title: str
    x_label: str
    y_label: str
    x_scale: Literal["linear", "log"] = "linear"
    y_scale: Literal["linear", "log"] = "linear"

    def __post_init__(self) -> None:
        for value in (self.title, self.x_label, self.y_label):
            _string(value, "plot label")
        if self.x_scale not in {"linear", "log"} or self.y_scale not in {"linear", "log"}:
            raise ValueError("axis scale must be linear or log")


def _xml(value: str) -> str:
    if any(not (char in "\t\n\r" or 0x20 <= ord(char) <= 0xD7FF or 0xE000 <= ord(char) <= 0xFFFD or 0x10000 <= ord(char) <= 0x10FFFF) for char in value):
        raise ValueError("SVG labels must be valid XML text")
    return html.escape(value)


def _axis(values: list[float], scale: str):
    if scale == "log" and any(value <= 0 for value in values):
        raise ValueError("log axes require positive coordinates and timing bounds")
    low, high = min(values), max(values)
    # Subtract before converting to binary64. Adjacent integer counts can
    # exceed its precision, and opposite-sign float endpoints can overflow.
    origin = Fraction(low)
    span = Fraction(high) - origin
    # A relative logarithm retains nearby values whose rounded logarithms
    # would be identical. Wide domains use log differences to avoid overflow.
    narrow_log = scale == "log" and span <= low
    log_low = log_span = 0.0
    if scale == "log":
        log_low = math.log(low)
        log_span = math.log1p(float(span / origin)) if narrow_log else math.log(high) - log_low

    def position(value: float) -> float:
        if low == high:
            return 0.5
        if scale == "log" and not narrow_log:
            return (math.log(value) - log_low) / log_span
        offset = Fraction(value) - origin
        if narrow_log:
            return math.log1p(float(offset / origin)) / log_span
        return float(offset / span)

    return position


def render_coordinate_svg(evidence: Evidence, layout: RunLayout, plot: CoordinatePlot) -> bytes:
    """Point timings with recorded marginal intervals; gaps never imply a rerun.

    Coordinates are supplied by consumers. Lines follow numeric x order and
    break at unavailable rows. No resampling, conversion or inference occurs.
    """
    _, selected, origins = _select(evidence, layout)
    coordinates = [row.coordinate for row in layout.rows]
    if any(value is None for value in coordinates):
        raise ValueError("coordinate plots require a coordinate for every row")
    xs = [_coordinate(value) for value in coordinates]
    if len(set(xs)) != len(xs):
        raise ValueError("coordinate plot rows must have unique coordinates")
    ordered = sorted(layout.rows, key=lambda row: _coordinate(row.coordinate))
    estimates = [estimate for cells in selected.values() for estimate in cells.values()]
    ys = [value for estimate in estimates for value in (estimate.point, estimate.lower, estimate.upper) if value is not None]
    x, y = _axis(xs, plot.x_scale), _axis(ys, plot.y_scale)
    width, height = 960, 530 + 42 * len(layout.series)
    identity = _run_digest(*serialize_evidence(evidence))
    description = f"Run {identity}. {layout.statistic} timing ({layout.unit}). Recorded marginal timing intervals; no ratio interval or significance claim. "
    description += " ".join(f"{item.label}: {origins[item.name].attribution()}." for item in layout.series)
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-labelledby="title description" data-run-id="{identity}">',
        f'<title id="title">{_xml(plot.title)}</title>',
        f'<desc id="description">{_xml(description)}</desc>',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        '<g font-family="sans-serif" font-size="13" fill="#222222">',
        f'<text x="80" y="28">{_xml(plot.title)}</text>',
        '<path d="M 80 60 V 420 H 900" stroke="#222222" fill="none"/>',
        f'<text x="490" y="475" text-anchor="middle">{_xml(plot.x_label)} ({plot.x_scale})</text>',
        f'<text transform="translate(18 240) rotate(-90)" text-anchor="middle">{_xml(plot.y_label)} ({layout.unit}, {plot.y_scale})</text>',
    ]
    for value, label in sorted(_number_labels(xs).items()):
        px = 80 + 820 * x(value)
        lines.append(f'<text x="{px:.6f}" y="444" text-anchor="middle">{label}</text>')
    for value, label in sorted(_number_labels([min(ys), max(ys)]).items()):
        py = 420 - 360 * y(value)
        lines.extend([f'<path d="M 80 {py:.6f} H 900" stroke="#dddddd"/>', f'<text x="72" y="{py:.6f}" text-anchor="end">{label}</text>'])
    colors = ("#267394", "#9c4420", "#527a28", "#7955a1", "#a52d62")
    for index, item in enumerate(layout.series):
        color = colors[index % len(colors)]
        lines.append(f'<g stroke="{color}" fill="{color}" stroke-dasharray="{index + 2} 2" data-series="{_xml(item.name)}">')
        previous = None
        for row in ordered:
            estimate = selected[item.name].get(row.key)
            if estimate is None:
                previous = None
                continue
            px, py = 80 + 820 * x(_coordinate(row.coordinate)), 420 - 360 * y(estimate.point)
            if previous is not None:
                lines.append(f'<path d="M {previous[0]:.6f} {previous[1]:.6f} L {px:.6f} {py:.6f}" fill="none"/>')
            previous = (px, py)
            if estimate.lower is not None and estimate.upper is not None:
                lower, upper = 420 - 360 * y(estimate.lower), 420 - 360 * y(estimate.upper)
                lines.append(
                    f'<path d="M {px:.6f} {lower:.6f} V {upper:.6f} M {px - 4:.6f} {lower:.6f} H {px + 4:.6f} M {px - 4:.6f} {upper:.6f} H {px + 4:.6f}" stroke-dasharray="none"/>'
                )
            tooltip = f"{item.label}, {row.label}, x={row.coordinate}: {_format_estimate(estimate, layout.unit)}; {origins[item.name].attribution()}"
            lines.append(
                f'<circle cx="{px:.6f}" cy="{py:.6f}" r="{4 + index % 4}" fill="none" stroke-width="1.5" stroke-dasharray="none"><title>{_xml(tooltip)}</title></circle>'
            )
        legend_y = 505 + 42 * index
        lines.extend(
            [
                f'<path d="M 55 {legend_y - 5} H 72" fill="none"/>',
                f'<text x="80" y="{legend_y}" stroke="none">{_xml(item.label)} — {_xml(origins[item.name].attribution(compact=True))}</text>',
                f'<text x="80" y="{legend_y + 17}" stroke="none">{len(selected[item.name])} selected; {len(layout.rows) - len(selected[item.name])} unavailable rows</text>',
                "</g>",
            ]
        )
    lines.extend(
        [
            f'<text x="80" y="{height - 28}">Statistic: {layout.statistic}; recorded marginal timing intervals; no significance test.</text>',
            f'<text x="80" y="{height - 11}" font-size="11">Run: {identity}</text>',
            "</g>",
            "</svg>",
        ]
    )
    return ("\n".join(lines) + "\n").encode("utf-8")


def render_run_ratios(evidence: Evidence, layout: RunLayout) -> bytes:
    """One explicitly configured numerator/denominator point-ratio figure."""
    run, selected, origins = _select(evidence, layout)
    if len(layout.comparisons) != 1:
        raise ValueError("ratio SVG requires exactly one comparison")
    a, b = layout.comparisons[0]
    reasons = () if isinstance(run, SuiteRun) else _ratio_incompatibilities(evidence, run)
    if origins[a].phase != origins[b].phase and reasons:
        raise ValueError(f"cross-phase ratio figure is ineligible: {reasons}")
    keys = [row for row in layout.rows if row.key in selected[a] and row.key in selected[b]]
    if not keys:
        raise ValueError("ratio SVG requires at least one available paired row")
    if isinstance(run, SuiteRun):
        cases = _comparison_cases(origins)
        for row in keys:
            rejected = comparison_for_run(run, cases[a][row.key], cases[b][row.key])
            if rejected:
                raise ValueError(f"ratio figure row {row.key} is ineligible: {rejected}")
    samples = [Sample(tuple((row.key, selected[name][row.key]) for row in keys), layout.statistic, layout.unit) for name in (a, b)]
    labels = {item.name: item.label for item in layout.series}
    table = TableLayout(
        tuple((row.key, row.label) for row in keys),
        f"{labels[a]} ({origins[a].attribution(compact=True)})",
        f"{labels[b]} ({origins[b].attribution(compact=True)})",
        layout.unit,
    )
    identity = _run_digest(*serialize_evidence(evidence))
    description = f"Run {identity}. Numerator time / denominator time, point estimates. Greater than one means less denominator time. No ratio interval or significance test. {len(keys)} paired rows; {len(layout.rows) - len(keys)} unavailable rows omitted."
    description += f" Numerator: {labels[a]} ({origins[a].attribution()}). Denominator: {labels[b]} ({origins[b].attribution()})."
    # The comparison is presentation only; retain the originating run binding.
    return _render_ratio_svg(
        ComparisonSet(*samples), table, description=description, caption="Numerator/denominator point ratio; dashed line = 1", identity=identity
    )
