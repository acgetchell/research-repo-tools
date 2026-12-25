"""Strict TOML adapter for publishing shared comparison or complete-run evidence."""

import dataclasses
import json
import posixpath
import tomllib
from collections import ChainMap
from collections.abc import Mapping
from pathlib import Path
from typing import cast
from urllib.parse import quote

from research_repo_tools.complete_runs import run_identity
from research_repo_tools.criterion import COMPARISON_SCHEMA, _markdown_text, _unit, parse_comparison
from research_repo_tools.evidence import (
    Evidence,
    Provenance,
    _digest,
    _fingerprint_contents,
    _load_json,
    _object,
    _string,
    _string_pairs,
    compare_provenance,
    deterministic_json,
    fingerprint_files,
    parse_evidence,
    sha256,
)
from research_repo_tools.files import _validate_distinct_paths
from research_repo_tools.markdown import _generated_report_layout, _GeneratedLinks
from research_repo_tools.publication import (
    GitCheck,
    GlobCheck,
    MarkerPair,
    PublicationPlan,
    RunSelectionCheck,
    TableLayout,
    _inventory,
    _inventory_case_sensitive,
    _path,
    plan_outputs,
    plan_publication,
    render_svg,
    render_table,
    replace_section,
)
from research_repo_tools.release_policy import FixedValue, ReleaseRule
from research_repo_tools.release_tags import _github_repo_url, validate_semver
from research_repo_tools.text_lines import _physical_lines
lazy from research_repo_tools.measurement import _CargoLock

__all__ = ["load_publication"]


def _table(value: object, context: str, required: set[str], optional: set[str] | frozenset[str] = frozenset()) -> dict[str, object]:
    table = _object(value, context)
    if required - table.keys() or table.keys() - required - optional:
        raise ValueError(f"{context}: required fields {sorted(required)}, optional fields {sorted(optional)}; found {sorted(table)}")
    return table


def _array(value: object, context: str) -> list[object]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{context} must be a nonempty array")
    return cast(list[object], value)


@dataclasses.dataclass(slots=True)
class _CrateInputs:
    """Keep supplemental archive bytes separate from files expected at the release tag."""

    root: Path
    paths: Mapping[str, str]
    inputs: dict[str, bytes]
    inventories: list[GlobCheck]
    archives: dict[str, bytes] = dataclasses.field(default_factory=dict)
    harnesses: dict[Provenance, tuple[dict[str, object], tuple[str, ...]]] = dataclasses.field(default_factory=dict)
    lockfiles: dict[tuple[Provenance, str], _CargoLock] = dataclasses.field(default_factory=dict)

    def harness(self, source: Provenance) -> tuple[dict[str, object], tuple[str, ...]]:
        """Share the verified declaration only within the same measured observation."""
        from research_repo_tools.measurement import _strings

        if source in self.harnesses:
            return self.harnesses[source]
        context = dict(source.context)
        raw = context.get("measurement-declaration")
        if raw is None:
            raise ValueError("supplemental archives require a retained lockfile declaration")
        declaration = _object(_load_json(raw.encode(), "measurement declaration"), "measurement declaration")
        paths = _strings(json.loads(context["harness-inventory"]), "harness inventory")
        patterns = _strings(declaration.get("harness"), "harness")
        sensitive = _inventory_case_sensitive(context)
        check = GlobCheck(patterns, paths, case_sensitive=sensitive)
        if check in self.inventories:
            observed = check.paths
        else:
            observed = _inventory(self.root, patterns, case_sensitive=sensitive)
            self.inventories.append(check)
        if observed != paths:
            raise ValueError("supplemental harness inventory differs from measured inputs")
        for path in paths:
            if path not in self.inputs:
                self.inputs[path] = _path(self.root, path).read_bytes()
        if _fingerprint_contents(paths, self.inputs.__getitem__) != source.harness_sha256:
            raise ValueError("supplemental harness fingerprint differs from measured inputs")
        self.harnesses[source] = declaration, paths
        return declaration, paths


def _verified_crate(files: _CrateInputs, retained: Evidence, source: Provenance, dependency: str, archive: str):
    """Bind a supplied crate to the owning observation before reading package metadata."""
    from research_repo_tools.release_evidence import MAX_CRATE_BYTES, _bounded_file, _cargo_identity
    from research_repo_tools.run_presentation import _VerifiedCrate
    from research_repo_tools.source_exports import parse_source_record

    root, inputs = files.root, files.inputs
    context = dict(source.context)
    declaration, paths = files.harness(source)
    dependencies = declaration.get("dependencies", {})
    if isinstance(dependencies, list):
        # Earlier common declarations serialized name/path pairs.
        pairs = _string_pairs(dependencies, "dependency name", "lockfile path")
        dependencies = dict(pairs)
        if len(dependencies) != len(pairs):
            raise ValueError("ambiguous retained dependency declaration")
    records = _object(declaration.get("dependency-records", {}), "dependency-records")
    lock = _string(records.get(dependency, _object(dependencies, "dependencies").get(dependency)), "measured lockfile")
    if lock not in paths and dependency not in records:
        raise ValueError("dependency lockfile is outside the measured harness")
    key = (source, lock)
    if key not in files.lockfiles:
        if lock not in inputs:
            inputs[lock] = _path(root, lock).read_bytes()
        # A common harness belongs to current even when it ran on the baseline.
        owner = dict(retained.sources)["current"] if lock in paths and declaration.get("harness-mode") == "common" else source
        export = dict(owner.context).get("source-export")
        if export is not None:
            receipt = parse_source_record(export, owner.revision)
            if receipt.git_files().get(lock, (None, False))[0] != sha256(inputs[lock]):
                raise ValueError(f"{lock} differs from the original exported lockfile")
        elif lock not in paths:
            raise ValueError("supplemental lockfile requires a verified source export")
        files.lockfiles[key] = _CargoLock(inputs[lock], lock)
    locked_version, package = files.lockfiles[key].package(dependency)
    version = context[f"dependency.{dependency}"]
    if locked_version != version:
        raise ValueError(f"{dependency} lockfile version differs from measured version")
    if dependency in records and sha256(deterministic_json(package)) != context.get(f"dependency-record.{dependency}"):
        raise ValueError(f"{dependency} package record differs from measurement")
    checksum = _digest(package.get("checksum"), f"{dependency} locked checksum")
    if archive not in files.archives:
        files.archives[archive] = _bounded_file(_path(root, archive), MAX_CRATE_BYTES)
    content = files.archives[archive]
    if sha256(content) != checksum:
        raise ValueError(f"{dependency} crate archive checksum differs from {lock}")
    commit, _ = _cargo_identity(content, dependency, version)
    return _VerifiedCrate(dependency, source, commit, checksum)


def _run_layout(raw: Mapping[str, object], retained: Evidence, files: _CrateInputs):
    """Resolve the report's series, version labels, rows, and comparison pairs against retained run evidence."""
    from research_repo_tools.complete_runs import CompleteRun, validate_run_evidence
    from research_repo_tools.criterion import _statistic
    from research_repo_tools.run_presentation import RunLayout, RunRow, SeriesSelection, _series_source
    from research_repo_tools.suite_runs import SuiteRun

    run = validate_run_evidence(retained)
    if not isinstance(run, (CompleteRun, SuiteRun)):
        raise ValueError("select an explicit trial before inspecting series")
    recorded_series = {series.name: series for series in run.series}
    series = []
    for value in _array(raw["series"], "series"):
        item = _table(value, "series selection", {"name", "label", "rows"}, {"label-version"})
        name = _string(item["name"], "series name")
        label = _string(item["label"], "series label")
        dependency = None
        crate = None
        if "label-version" in item:
            version_key = _string(item["label-version"], "label-version")
            if version_key != "release" and not version_key.startswith("dependency."):
                raise ValueError("label-version must be release or dependency.NAME")
            selected = recorded_series.get(name)
            if selected is None:
                raise ValueError("version label requires a retained series")
            suite, source = _series_source(retained, run, selected)
            if version_key.startswith("dependency."):
                dependency = version_key.removeprefix("dependency.")
                if isinstance(run, SuiteRun) and not suite:
                    raise ValueError(f"version label requires one owning suite observation: {selected.name}")
            version = dict(source.context).get(version_key)
            label += " " + _string(version, f"{selected.phase} recorded {version_key}")
            if dependency is not None and name in files.paths:
                crate = _verified_crate(files, retained, source, dependency, files.paths[name])
        series.append(
            SeriesSelection(
                name,
                label,
                tuple((key, _string(full_id, "benchmark")) for key, full_id in _object(item["rows"], "series rows").items()),
                dependency=dependency,
                _crate=crate,
            )
        )
    if files.paths.keys() - {item.name for item in series if item.dependency is not None}:
        raise ValueError("each crate archive must name a selected dependency series")
    rows = []
    for value in _array(raw["rows"], "rows"):
        item = _table(value, "run row", {"key", "label"}, {"coordinate"})
        # RunRow validates numbers without accepting booleans or coerced strings.
        from research_repo_tools.run_presentation import _coordinate

        rows.append(
            RunRow(_string(item["key"], "row key"), _string(item["label"], "row label"), _coordinate(item["coordinate"]) if "coordinate" in item else None)
        )
    pairs = []
    if "comparisons" in raw:
        for value in _array(raw["comparisons"], "comparisons"):
            item = _table(value, "comparison", {"numerator", "denominator"})
            pairs.append((_string(item["numerator"], "numerator"), _string(item["denominator"], "denominator")))
    missing = raw.get("missing", "error")
    if missing not in ("error", "unavailable"):
        raise ValueError("missing must be error or unavailable")
    return RunLayout(
        tuple(series), tuple(rows), _statistic(raw["statistic"]), _unit(raw["unit"]), "error" if missing == "error" else "unavailable", tuple(pairs)
    )


def _run_table_style(value: object):
    """Apply table defaults and validate interval placement, comparison columns, and their headings."""
    from research_repo_tools.run_presentation import RunTableStyle

    raw = _table(
        value,
        "run table style",
        set(),
        {"row-heading", "intervals", "timing-legend", "comparison-columns", "ratio-headings", "reduction-headings", "ratio-suffix"},
    )
    intervals = raw.get("intervals", "inline")
    if intervals not in ("inline", "below"):
        raise ValueError("intervals must be inline or below")
    legend = raw.get("timing-legend", False)
    if type(legend) is not bool:
        raise ValueError("timing-legend must be a boolean")

    def strings(field: str, default: tuple[str, ...]) -> tuple[str, ...]:
        if field not in raw:
            return default
        values = raw[field]
        if not isinstance(values, list):
            raise ValueError(f"{field} must be an array")
        return tuple(_string(item, field) for item in cast(list[object], values))

    columns = strings("comparison-columns", ("ratio", "reduction"))
    if any(column not in ("ratio", "reduction") for column in columns):
        raise ValueError("comparison columns must be unique ratio/reduction selections")
    return RunTableStyle(
        row_heading=_string(raw.get("row-heading", "Case"), "row heading"),
        intervals="inline" if intervals == "inline" else "below",
        timing_legend=legend,
        comparison_columns=tuple("ratio" if column == "ratio" else "reduction" for column in columns),
        ratio_headings=strings("ratio-headings", ()),
        reduction_headings=strings("reduction-headings", ()),
        ratio_suffix="" if raw.get("ratio-suffix", "") == "" else _string(raw["ratio-suffix"], "ratio suffix"),
    )


def load_publication(
    root: Path,
    configuration: str,
    *,
    identities: Mapping[str, tuple[str, str]] | None = None,
    artifacts_only: bool = False,
    crate_archives: Mapping[str, str] | None = None,
) -> PublicationPlan:
    """Load a v1 comparison or v2 complete-run publication and plan all outputs.

    Paths are root-relative POSIX names. No measurement or network access occurs.
    Each measured phase requires an independent commit and release pin.
    ReleaseRule selectors bind package/report captures to those release identities.
    Optional GitHub links require a locally present current tag with exact blobs.
    Use plan_publication for historical schemas or consumer-specific rendering.
    """
    return _load_publication(root, configuration, identities=identities, artifacts_only=artifacts_only, require_all_phases=False, crate_archives=crate_archives)


def _load_publication(
    root: Path,
    configuration: str,
    *,
    identities: Mapping[str, tuple[str, str]] | None,
    artifacts_only: bool = False,
    require_all_phases: bool,
    crate_archives: Mapping[str, str] | None = None,
) -> PublicationPlan:
    root = root.resolve(strict=True)
    identities = dict[str, tuple[str, str]]() if identities is None else dict(identities)
    if identities.keys() - {"baseline", "current"}:
        raise ValueError("publication identities must name baseline/current phases")
    for identity in identities.values():
        if not isinstance(identity, tuple) or len(identity) != 2:
            raise ValueError("publication identity requires a (release, revision) tuple")
    config_bytes = _path(root, configuration).read_bytes()
    parsed = tomllib.loads(config_bytes.decode("utf-8"))
    schema = parsed.get("schema")
    if type(schema) is not int or schema not in (1, 2):
        raise ValueError("publication schema must be integer 1 or 2")
    required = {"schema", "document", "begin", "end", "unit", "rows", "provenance", "references"}
    optional = {"svg", "links", "repository", "tag-policy", "prose-file", "current-sources", "current-harness", "formatter"}
    if schema == 1:
        if bool(crate_archives):
            raise ValueError("crate archives require publication schema 2")
        required |= {"payload", "manifest"}
        optional |= {"baseline-label", "current-label"}
    else:
        required |= {"statistic", "series"}
        optional |= {"payload", "manifest", "archive", "missing", "comparisons", "plot", "csv", "table", "measurement", "release", "trial"}
    if artifacts_only:
        if schema != 2:
            raise ValueError("artifacts-only requires complete-run publication schema 2")
        required -= {"document", "begin", "end", "references"}
        optional |= {"document", "begin", "end", "references"}
    raw = _table(
        parsed,
        "publication",
        required,
        optional,
    )
    names = {} if artifacts_only else {"document": _string(raw["document"], "document")}
    inputs = {configuration: config_bytes}
    run_checks = []
    if schema == 2 and "archive" in raw:
        from research_repo_tools.run_reports import _latest_selection

        if "payload" in raw or "manifest" in raw:
            raise ValueError("select either an archive or both payload and manifest; never fall back from scratch")
        retained, names["payload"], names["manifest"], history = _latest_selection(root, _string(raw["archive"], "archive"))
        if configuration in history:
            raise ValueError("publication configuration must not alias retained history")
        inputs.update(history)
        run_checks.append(RunSelectionCheck(_string(raw["archive"], "archive"), run_identity(retained)))
    else:
        if not {"payload", "manifest"} <= raw.keys():
            raise ValueError("publication requires both payload and manifest, or a complete-run archive")
        names.update({key: _string(raw[key], key) for key in ("payload", "manifest")})
        _validate_distinct_paths(tuple(_path(root, name) for name in (configuration, *names.values())))
        inputs.update({name: _path(root, name).read_bytes() for name in (names["payload"], names["manifest"])})
        retained = parse_evidence(inputs[names["payload"]], inputs[names["manifest"]])
    # Do not lose aliases before the shared planner checks the complete inventory.
    _validate_distinct_paths(tuple(_path(root, name) for name in (configuration, *names.values())))
    if schema == 1 and retained.payload_schema != COMPARISON_SCHEMA:
        raise ValueError(f"publication schema 1 requires {COMPARISON_SCHEMA}; use schema 2 for complete-run evidence ({retained.payload_schema})")
    from research_repo_tools.complete_runs import validate_run_evidence
    from research_repo_tools.scheduled_runs import ScheduledRun, select_trial
    from research_repo_tools.suite_runs import SuiteRun

    run = validate_run_evidence(retained) if schema == 2 else None
    current_only = isinstance(run, SuiteRun) and run.current_only
    if schema == 2:
        if isinstance(run, SuiteRun) and run.first_release:
            raise ValueError("first-release evidence requires complete-run report promotion")
        if "release" in raw and "measurement" not in raw:
            raise ValueError("publication release policy requires a measurement declaration")
        if "measurement" in raw:
            from research_repo_tools.common_measurement import validate_run_policy
            from research_repo_tools.measurement import _parse_measurement

            policy_name = _string(raw["measurement"], "measurement")
            _validate_distinct_paths(tuple(_path(root, name) for name in (policy_name, configuration, *names.values())))
            inputs[policy_name] = _path(root, policy_name).read_bytes()
            measurement = _parse_measurement(inputs[policy_name])
            release = raw.get("release", not artifacts_only)
            if type(release) is not bool:
                raise ValueError("publication release must be a boolean")
            validate_run_policy(retained, measurement, release=release)
            if not artifacts_only:
                if "archive" not in raw:
                    raise ValueError("policy-checked document publication requires retained immutable archive evidence")
                from research_repo_tools.suite_measurement import SuiteMeasurementPlan

                if not isinstance(measurement, SuiteMeasurementPlan):
                    raw = ChainMap(raw, {"current-sources": list(measurement.sources), "current-harness": list(measurement.harness)})
        if current_only and (raw.get("comparisons") or "svg" in raw):
            if isinstance(run, SuiteRun) and run.comparison_skipped:
                raise ValueError("current-only series publication requires absolute timings")
            raise ValueError("initial series baseline publication requires absolute timings")
        if (
            not artifacts_only
            and not current_only
            and dict(dict(retained.sources)["current"].context)["release"] == dict(dict(retained.sources)["baseline"].context)["release"]
        ):
            raise ValueError("same-release local comparisons cannot be published as release documentation")
    selected_trial = None
    if isinstance(run, ScheduledRun):
        if "trial" not in raw:
            raise ValueError("scheduled README publication requires an explicit trial")
        from research_repo_tools.complete_runs import _integer

        selected_trial = (_integer(raw["trial"], "trial"), run_identity(retained))
        retained = select_trial(retained, selected_trial[0])
    elif "trial" in raw:
        raise ValueError("trial selection requires scheduled evidence")
    suite_evidence = isinstance(run, (SuiteRun, ScheduledRun))
    phases = ("current",) if current_only else ("baseline", "current")
    if require_all_phases and set(identities) != set(phases):
        raise ValueError(f"README publication requires explicit release and revision assertions for {', '.join(phases)}")
    if set(identities) - set(phases):
        raise ValueError("publication identities differ from acquisition phases")
    pins = _table(raw["provenance"], "provenance", set(phases))
    sources = dict(retained.sources)
    tag_policy = raw.get("tag-policy", "existing")
    if tag_policy not in {"existing", "prepare"}:
        raise ValueError("tag-policy must be existing or prepare")
    releases: dict[str, str] = {}
    checks = []
    for name in phases:
        pin = _table(pins[name], f"provenance.{name}", set(), {"revision", "release", "source-sha256", "harness-sha256", "context", "verify-tag"})
        if name in identities:
            for key, supplied in zip(("release", "revision"), identities[name], strict=True):
                if key in pin and pin[key] != supplied:
                    raise ValueError(f"{name} {key} conflicts with configured identity")
                pin[key] = supplied
        if not {"revision", "release"} <= pin.keys():
            raise ValueError(f"{name} requires independent release and revision assertions in configuration or CLI")
        release = _string(pin["release"], f"{name} release")
        validate_semver(release)
        releases[name] = release
        context = {key: _string(value, f"{name} context {key}") for key, value in _object(pin.get("context", {}), f"{name} context").items()}
        if "release" in context:
            raise ValueError("provenance context.release must be configured through release")
        context["release"] = release
        expected = Provenance(
            _string(pin["revision"], f"{name} revision"),
            _string(pin["source-sha256"], "source-sha256") if "source-sha256" in pin else None,
            _string(pin["harness-sha256"], "harness-sha256") if "harness-sha256" in pin else None,
            tuple(context.items()),
        )
        fields = ["revision", *(f"context.{key}" for key in context)]
        fields.extend(key.replace("-", "_") for key in ("source-sha256", "harness-sha256") if key in pin)
        if name not in sources:
            raise ValueError(f"publication evidence is missing the {name} source")
        compatible = compare_provenance(sources[name], expected, fields=fields)
        if not compatible.compatible:
            raise ValueError(f"publication {name} provenance differs or is unknown: {compatible.differences}")
        verify = pin.get("verify-tag", False)
        if type(verify) is not bool:
            raise ValueError("provenance verify-tag must be a boolean")
        if verify:
            checks.append(GitCheck(release, revision=expected.revision))
    values = {"tag": releases["current"], "version": releases["current"].removeprefix("v")}
    if "baseline" in releases:
        values["previous-tag"] = releases["baseline"]
    references = []
    selected_sources: set[str] = set()
    for item in _array(raw["references"], "references") if not artifacts_only else []:
        rule = _table(item, "publication reference", {"path", "pattern", "source"}, {"count", "exclude"})
        source = _string(rule["source"], "reference source")
        if source not in values:
            raise ValueError(f"publication reference source must be one of: {', '.join(sorted(values))}")
        selected_sources.add(source)
        count = rule.get("count", 1)
        if type(count) is not int:
            raise ValueError("publication reference count must be a positive integer")
        references.append(
            ReleaseRule(
                _string(rule["path"], "reference path"),
                _string(rule["pattern"], "reference pattern"),
                replacement=FixedValue(values[source]),
                count=count,
                exclude=_string(rule["exclude"], "reference exclude") if "exclude" in rule else None,
            )
        )
    if not artifacts_only and selected_sources != set(values):
        if "baseline" in releases:
            raise ValueError("publication references must check the current version and both report tags (version, tag, previous-tag)")
        raise ValueError("series baseline publication references must check the current version and tag")
    document = names.get("document", "README.md")
    if tag_policy == "prepare":
        from research_repo_tools.release_discovery import _tag_version

        if "repository" not in raw:
            raise ValueError("prepare policy requires a repository for existing-tag verification")
        if dict(sources["current"].context).get("mode") != "working-tree" or (
            "baseline" in releases and _tag_version(releases["current"]) <= _tag_version(releases["baseline"])
        ):
            raise ValueError("prepare policy requires prospective working-tree evidence newer than its baseline")
        if not suite_evidence and not {"current-sources", "current-harness"} <= raw.keys():
            raise ValueError("prepare policy requires current-sources and current-harness inventories")
    inventories: list[GlobCheck] = []
    files = _CrateInputs(root, dict(crate_archives or {}), inputs, inventories)
    if suite_evidence:
        if {"current-sources", "current-harness"} & raw.keys():
            raise ValueError("suite evidence derives current input checks from its per-suite declarations")
        if not artifacts_only or tag_policy == "prepare":
            from research_repo_tools.suite_runs import publication_inputs

            suite_inputs, suite_checks = publication_inputs(root, retained)
            for path, content in suite_inputs.items():
                if inputs.setdefault(path, content) != content:
                    raise ValueError("suite publication input changed during planning")
            inventories.extend(suite_checks)
    current_context = dict(sources["current"].context)
    for field, attribute in (("current-sources", "source_sha256"), ("current-harness", "harness_sha256")):
        if field in raw:
            patterns = tuple(_string(item, field) for item in _array(raw[field], field))
            case_sensitive = _inventory_case_sensitive(current_context)
            inventory = _inventory(root, patterns, case_sensitive=case_sensitive)
            recorded_key = "source-inventory" if field == "current-sources" else "harness-inventory"
            if schema == 2 and sorted(json.loads(current_context[recorded_key])) != list(inventory):
                raise ValueError(f"{field} membership differs from the measured source")
            inventories.append(GlobCheck(patterns, inventory, case_sensitive=case_sensitive))
            if current_context.get("fingerprint-schema") != "research-repo-tools/files/v1":
                raise ValueError("current input checks require the shared fingerprint framing")
            expected = getattr(sources["current"], attribute)
            if expected is None or fingerprint_files(root, tuple(map(Path, inventory))) != expected:
                raise ValueError(f"{field} differ from the measured source")
            for name in inventory:
                inputs[name] = _path(root, name).read_bytes()
            if fingerprint_files(root, tuple(map(Path, inventory))) != expected or any(_path(root, name).read_bytes() != inputs[name] for name in inventory):
                raise ValueError(f"{field} changed while planning publication")
    figures: dict[str, bytes] = {}
    images: list[tuple[str, str]] = []
    if schema == 1:
        comparison = parse_comparison(retained.payload)
        rows = []
        for item in _array(raw["rows"], "rows"):
            row = _table(item, "publication row", {"benchmark", "label"})
            rows.append((_string(row["benchmark"], "benchmark"), _string(row["label"], "label")))
        layout = TableLayout(
            tuple(rows),
            _string(raw.get("baseline-label", releases["baseline"]), "baseline-label"),
            _string(raw.get("current-label", releases["current"]), "current-label"),
            _unit(raw["unit"]),
        )
        content = render_table(comparison, layout)
        if "svg" in raw:
            path = _string(raw["svg"], "svg")
            figures[path] = render_svg(comparison, layout)
            images.append((path, "Baseline/current timing point ratios"))
    else:
        from research_repo_tools.run_presentation import CoordinatePlot, render_coordinate_svg, render_run_ratios, render_run_table, serialize_run_csv

        run_layout = _run_layout(raw, retained, files)
        if files.archives.keys() & inputs.keys():
            raise ValueError("supplemental archives must be separate from measured inputs")
        content = render_run_table(retained, run_layout, style=_run_table_style(raw.get("table", {})))

        def artifact(path: str, data: bytes) -> None:
            if path in figures:
                raise ValueError("duplicate publication artifact path")
            figures[path] = data

        if "svg" in raw:
            path = _string(raw["svg"], "svg")
            artifact(path, render_run_ratios(retained, run_layout))
            images.append((path, "Selected timing point ratios"))
        if "plot" in raw:
            plot = _table(raw["plot"], "coordinate plot", {"path", "title", "x-label", "y-label"}, {"x-scale", "y-scale"})
            x_scale, y_scale = plot.get("x-scale", "linear"), plot.get("y-scale", "linear")
            if x_scale not in ("linear", "log") or y_scale not in ("linear", "log"):
                raise ValueError("axis scale must be linear or log")
            settings = CoordinatePlot(
                _string(plot["title"], "title"),
                _string(plot["x-label"], "x-label"),
                _string(plot["y-label"], "y-label"),
                "linear" if x_scale == "linear" else "log",
                "linear" if y_scale == "linear" else "log",
            )
            path = _string(plot["path"], "plot path")
            artifact(path, render_coordinate_svg(retained, run_layout, settings))
            images.append((path, settings.title))
        if "csv" in raw:
            path = _string(raw["csv"], "csv")
            artifact(path, serialize_run_csv(retained, run_layout))
    if selected_trial is not None:
        trial, complete_identity = selected_trial
        content = (
            f"Complete run: `{complete_identity}`.\n\n"
            f"Trial {trial} of this complete run (separate trial; no pooled significance claim).\n\n"
            + content.replace("Run: ", "Selected trial run (CSV/plot identity): ", 1)
        )
    if artifacts_only:
        if not figures:
            raise ValueError("artifacts-only requires at least one plot, svg or csv output")
        if "document" in raw:
            _validate_distinct_paths(tuple(_path(root, name) for name in (_string(raw["document"], "document"), *figures)))
        for selection in run_checks:
            _validate_distinct_paths((root / selection.archive, *(_path(root, name) for name in figures)))
        if suite_evidence and tag_policy == "prepare":
            paths = tuple(dict.fromkeys([*(name for name in inputs if name != configuration), *figures]))
            checks.append(GitCheck(releases["current"], paths, allow_missing=True))
        plan = plan_outputs(root, figures, inputs=inputs | files.archives)
        plan = dataclasses.replace(plan, git_checks=tuple(checks), glob_checks=tuple(inventories), run_checks=tuple(run_checks))
        from research_repo_tools.publication import _verify_plan

        _verify_plan(plan)
        return plan
    content = _generated_report_layout(_physical_lines(content))
    if schema == 2:
        content += "\n"
    repository = _github_repo_url(_string(raw["repository"], "repository")) if "repository" in raw else None
    link_paths: list[str] = []

    def link(name: str, *, image: bool = False) -> str:
        _path(root, name)
        link_paths.append(name)
        if repository not in (None, ""):
            repo = repository.removeprefix("https://github.com/")
            base = (
                f"https://raw.githubusercontent.com/{repo}/{quote(releases['current'], safe='')}/"
                if image
                else f"{repository}/blob/{quote(releases['current'], safe='')}/"
            )
            return base + quote(name, safe="/")
        # Relative to the document, including documents in nested directories.
        return quote(posixpath.relpath(name, posixpath.dirname(document) or "."), safe="/.")

    markers = MarkerPair(_string(raw["begin"], "begin"), _string(raw["end"], "end"))
    original_document = _path(root, document).read_bytes()
    surrounding = replace_section(original_document, markers, "").decode("utf-8", errors="surrogateescape")
    prose = ""
    if "prose-file" in raw:
        prose_path = _string(raw["prose-file"], "prose-file")
        inputs[prose_path] = _path(root, prose_path).read_bytes()
        prose = inputs[prose_path].decode("utf-8").rstrip()
    links = _GeneratedLinks(surrounding + "\n" + prose)
    if schema == 2:
        content += links.render("Complete run evidence", link(names["payload"]), prefix="- ") + "\n"
        content += links.render("Evidence envelope", link(names["manifest"]), prefix="- ") + "\n"
        if "csv" in raw:
            content += links.render("Selected timings CSV", link(_string(raw["csv"], "csv")), prefix="- ") + "\n"
    if "prose-file" in raw:
        content += "\n" + prose + "\n"
    if images:
        content = "".join(links.render(_markdown_text(label), link(path, image=True), image=True) + "\n\n" for path, label in images) + content
    if "links" in raw:
        if not content.rstrip().rsplit("\n", 1)[-1].startswith("- "):
            content += "\n"
        for item in _array(raw["links"], "links"):
            entry = _table(item, "publication link", {"label", "path"})
            label, path = _string(entry["label"], "link label"), _string(entry["path"], "link path")
            content += links.render(_markdown_text(label), link(path), prefix="- ") + "\n"
    content += links.definitions()
    for name in link_paths:
        if name not in figures and name != document and name not in inputs:
            inputs[name] = _path(root, name).read_bytes()
    if repository not in (None, ""):
        # Verify every retained artifact/reference and generated figure, whether
        # linked directly or used to establish a link's release identity.
        paths = tuple(dict.fromkeys([*(name for name in inputs if name != configuration), *(rule.path for rule in references), *link_paths]))
        checks.append(GitCheck(releases["current"], paths, allow_missing=tag_policy == "prepare"))
    formatter = _string(raw["formatter"], "formatter") if "formatter" in raw else None
    if formatter is not None:
        _validate_distinct_paths(tuple(_path(root, name) for name in (formatter, document, *figures)))
        inputs[formatter] = _path(root, formatter).read_bytes()
    plan = plan_publication(
        root,
        document,
        markers,
        content,
        inputs=inputs | files.archives,
        figures=figures,
        references=references,
        git_checks=checks,
        glob_checks=inventories,
        run_checks=run_checks,
        formatter=formatter,
    )
    if dict(plan.originals)[document] != original_document:
        raise ValueError("publication document changed during link rendering")
    return plan
