"""Immutable complete-run history and validated latest selection."""

import re
from pathlib import Path
from typing import Literal

from research_repo_tools.complete_runs import _render_run_v1, _render_run_v2, _render_wrapped_report, _run_digest, render_run, validate_run_evidence
from research_repo_tools.evidence import Evidence, _load_json, _object, _string, deterministic_json, parse_evidence, serialize_evidence
from research_repo_tools.files import _read_if_present, _validate_distinct_paths
from research_repo_tools.markdown import _GeneratedLinks
from research_repo_tools.publication import PublicationPlan, _path, _publication_name, plan_outputs
from research_repo_tools.release_pairs import FirstRelease, ReleasePair
from research_repo_tools.report_inventory import _ReportConfiguration, report_configuration

__all__ = ["load_latest_run", "load_run_report_plan"]

_INDEX = "research-repo-tools/run-index/v2"
_LEGACY_INDEX = "research-repo-tools/run-index/v1"
_LATEST = "research-repo-tools/latest-run/v1"

type _ReportRenderer = Literal[1, 2, 3, 4]


def _report_renderer(value: object) -> _ReportRenderer:
    if type(value) is not int or value not in {1, 2, 3, 4}:
        raise ValueError("unsupported retained report renderer")
    return value


def _entry(evidence: Evidence) -> dict[str, str]:
    from research_repo_tools.suite_runs import SuiteRun

    run = validate_run_evidence(evidence)
    labels = {}
    if isinstance(run, SuiteRun) and run.current_only and (series := run.plan.benchmark_series) is not None:
        labels["current_series" if run.comparison_skipped else "benchmark_series"] = series.name
    return {"id": _run_digest(*serialize_evidence(evidence)), **labels, **{name: dict(source.context)["release"] for name, source in evidence.sources}}


def _parse_entry(value: object) -> dict[str, str]:
    raw = _object(value, "run entry")
    labels = raw.keys() & {"baseline", "benchmark_series", "current_series"}
    if len(labels) > 1:
        raise ValueError("conflicting release labels in run entry")
    _object(raw, "run entry", {"id", "current"} | labels)
    entry = {name: _string(value, name) for name, value in raw.items()}
    if re.fullmatch(r"[0-9a-f]{64}", entry["id"]) is None:
        raise ValueError("invalid run identity")
    if "baseline" in entry:
        ReleasePair(entry["current"], entry["baseline"])
    elif FirstRelease(entry["current"]).current != entry["current"]:
        raise ValueError("first-release run entry requires a canonical release")
    return entry


def _targets(archive: str, identity: str) -> tuple[str, str, str]:
    stem = f"{archive}/runs/{identity}"
    return f"{stem}/run.json", f"{stem}/evidence.json", f"{stem}/report.md"


def _stored_runs(root: Path) -> set[str]:
    if not root.exists():
        return set()
    if root.is_symlink() or root.is_junction() or not root.is_dir():
        raise ValueError("run history must be a regular directory")
    result = set()
    for path in root.iterdir():
        if path.is_symlink() or path.is_junction() or not path.is_dir():
            raise ValueError("run history entries must be regular directories")
        children = {child.name for child in path.iterdir()}
        # Empty directories may remain after a successful file rollback.
        if not children:
            continue
        if children != {"run.json", "evidence.json", "report.md"}:
            raise ValueError("partial retained run directory")
        result.add(path.name)
    return result


def _history(root: Path, archive: str) -> tuple[dict[str, dict[str, str]], dict[str, _ReportRenderer], dict[str, bytes], dict[str, str] | None]:
    """Verify the index, latest pointer, and retained run directories together, accepting an empty history on first use."""
    _publication_name(archive)
    inputs: dict[str, bytes] = {}
    entries = {}
    renderers: dict[str, _ReportRenderer] = {}
    index_name, latest_name = f"{archive}/index.json", f"{archive}/latest.json"
    index_path, latest_path = _path(root, index_name), _path(root, latest_name)
    run_root = root / archive / "runs"
    stored = _stored_runs(run_root)
    if index_path.exists() != latest_path.exists():
        raise ValueError("partial retained history: index and latest pointer are required together")
    if not index_path.exists():
        if stored:
            raise ValueError("partial retained history without an index")
        return entries, renderers, inputs, None
    inputs[index_name] = index_path.read_bytes()
    raw = _object(_load_json(inputs[index_name], "run index"), "run index", {"schema", "runs"})
    if raw["schema"] not in (_INDEX, _LEGACY_INDEX) or not isinstance(raw["runs"], list) or not raw["runs"]:
        raise ValueError("invalid run index")
    for value in raw["runs"]:
        if raw["schema"] == _INDEX:
            indexed = _object(value, "versioned run entry")
            if "report_renderer" not in indexed:
                raise ValueError("versioned run entry requires a report renderer")
            renderer = _report_renderer(indexed.pop("report_renderer"))
            entry = _parse_entry(indexed)
        else:
            renderer = 1
            entry = _parse_entry(_object(value, "legacy run entry", {"id", "baseline", "current"}))
        if "baseline" not in entry and renderer < 3:
            raise ValueError("first-release history requires report renderer 3 or later")
        identity = entry["id"]
        if identity in entries:
            raise ValueError("duplicate run index entry")
        targets = _targets(archive, identity)
        for name in targets:
            inputs[name] = _path(root, name).read_bytes()
        evidence = parse_evidence(inputs[targets[0]], inputs[targets[1]])
        if renderer == 1:
            report = _render_run_v1(evidence)
        elif renderer == 2:
            report = _render_run_v2(evidence, report_path=targets[2], payload_path=targets[0], manifest_path=targets[1])
        else:
            report = _render_wrapped_report(evidence, renderer=renderer, report_path=targets[2], payload_path=targets[0], manifest_path=targets[1])
        if _entry(evidence) != entry or inputs[targets[2]] != report:
            raise ValueError("retained run identity, labels or report do not match the index")
        entries[identity] = entry
        renderers[identity] = renderer
    if stored != set(entries):
        raise ValueError("retained run directories do not match the complete index")
    inputs[latest_name] = latest_path.read_bytes()
    pointer = _object(_load_json(inputs[latest_name], "latest run"), "latest run", {"schema", "run"})
    if pointer["schema"] != _LATEST:
        raise ValueError("unsupported latest-run schema")
    latest = _parse_entry(pointer["run"])
    if entries.get(latest["id"]) != latest:
        raise ValueError("latest pointer does not identify an indexed complete run")
    return entries, renderers, inputs, latest


def load_latest_run(root: Path, archive: str) -> Evidence:
    """Verify the complete index, run bytes and pointer without recapturing a host."""
    evidence, _, _, _ = _latest_selection(root, archive)
    return evidence


def _latest_selection(root: Path, archive: str) -> tuple[Evidence, str, str, dict[str, bytes]]:
    """Retain every history validation input for a stale-safe publication plan."""
    _, _, inputs, latest = _history(root.resolve(strict=True), archive)
    if latest is None:
        raise ValueError("no retained latest run")
    payload, manifest, _ = _targets(archive, latest["id"])
    return parse_evidence(inputs[payload], inputs[manifest]), payload, manifest, inputs


def load_run_report_plan(root: Path, configuration: str, *, payload: str | None = None, manifest: str | None = None) -> PublicationPlan:
    """Plan schema-2 promotion or offline rerender as one recoverable transaction.

    Explicit input paths never fall back to retained history, even when both are
    missing. Omit both paths to use the validated latest pointer after scratch cleanup.
    """
    root = root.resolve(strict=True)
    return _plan_run_report(root, configuration, report_configuration(root, configuration), payload=payload, manifest=manifest)


def _plan_run_report(root: Path, configuration: str, config: _ReportConfiguration, *, payload: str | None, manifest: str | None) -> PublicationPlan:
    config_bytes, raw = config
    if raw["schema"] != 2:
        raise ValueError("complete report schema must be integer 2")
    current, archive, title = (_string(raw[key], key) for key in ("current", "archive", "title"))
    if (payload is None) != (manifest is None):
        raise ValueError("promotion requires both payload and manifest")
    mutable = (current, f"{archive}/index.json", f"{archive}/latest.json", f"{archive}/README.md")
    _validate_distinct_paths(
        tuple(_path(root, name) for name in (*mutable, configuration, *([payload, manifest] if payload is not None and manifest is not None else [])))
    )
    entries, renderers, history, latest = _history(root, archive)
    inputs = {configuration: config_bytes, **history}
    retained = _object(raw.get("retained-measurements", {}), "retained-measurements")
    if retained.keys() - entries.keys():
        raise ValueError("retained measurement does not identify an indexed run")
    policy = raw.get("measurement")
    if payload is None:
        if latest is None:
            raise ValueError("no retained latest run to rerender")
        # Choose once, from the verified index. Explicit promotions always use
        # the active declaration, even for identical, previously indexed bytes.
        policy = retained.get(latest["id"], policy)
        payload, manifest, _ = _targets(archive, latest["id"])
    assert manifest is not None
    for name in (payload, manifest):
        if name not in inputs:
            inputs[name] = _path(root, name).read_bytes()
    evidence = parse_evidence(inputs[payload], inputs[manifest])
    entry = _entry(evidence)
    if "measurement" in raw:
        from research_repo_tools.common_measurement import validate_run_policy
        from research_repo_tools.measurement import _parse_measurement

        policy_name = _string(policy, "measurement")
        _validate_distinct_paths(tuple(_path(root, name) for name in (policy_name, configuration, payload, manifest, *mutable)))
        inputs[policy_name] = _path(root, policy_name).read_bytes()
        validate_run_policy(evidence, _parse_measurement(inputs[policy_name]), release=raw.get("release") is True)
    targets = _targets(archive, entry["id"])
    # Reserve the whole history directory, including case/Unicode aliases on
    # every host. A current report inside it would corrupt the next index read.
    _validate_distinct_paths((_path(root, current), root / archive / "runs"))
    entries[entry["id"]] = entry
    renderers.setdefault(entry["id"], 4)
    data, envelope = serialize_evidence(evidence)
    # Existing report bytes remain immutable, even when the latest selection
    # predates the current presentation. Only the mutable current report migrates.
    retained_report = history.get(targets[2])
    if retained_report is None:
        retained_report = render_run(evidence, report_path=targets[2], payload_path=targets[0], manifest_path=targets[1])
    outputs = dict(zip(targets, (data, envelope, retained_report), strict=True))
    outputs[current] = render_run(evidence, title=title, report_path=current, payload_path=targets[0], manifest_path=targets[1])
    outputs[f"{archive}/index.json"] = deterministic_json(
        {"schema": _INDEX, "runs": [{**entries[key], "report_renderer": renderers[key]} for key in sorted(entries)]}
    )
    outputs[f"{archive}/latest.json"] = deterministic_json({"schema": _LATEST, "run": entry})
    links = _GeneratedLinks("")
    outputs[f"{archive}/README.md"] = (
        "# Complete performance runs\n\n"
        + "\n".join(
            links.render(
                (
                    f"{item['current']} vs {item['baseline']}"
                    if "baseline" in item
                    else f"{item['current']} ({item['benchmark_series']} baseline)"
                    if "benchmark_series" in item
                    else f"{item['current']} ({item['current_series']} current only)"
                    if "current_series" in item
                    else f"{item['current']} (first release)"
                )
                + f" — {key}",
                f"runs/{key}/report.md",
                prefix="- ",
            )
            for key, item in sorted(entries.items())
        )
        + "\n"
        + links.definitions()
    ).encode("utf-8")
    # Mutable pointer/index observations are checked against the planner's
    # snapshot; immutable evidence remains a validated input and output.
    observed = {}
    for name in mutable:
        path = _path(root, name)
        observed[name] = history[name] if name in history else _read_if_present(path)
        inputs.pop(name, None)
    plan = plan_outputs(root, outputs, inputs=inputs, immutable=targets)
    originals = dict(plan.originals)
    if any(originals[name] != prior for name, prior in observed.items()):
        raise ValueError("retained selection changed during promotion planning")
    return plan
