"""Configured benchmark measurement and independently captured source provenance."""

import json
import tempfile
import tomllib
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from research_repo_tools._parsed_values import positive_integer
from research_repo_tools.criterion import COMPARISON_SCHEMA, Sample, Statistic, Unit, _statistic, _unit, collect_sample, compare_samples, serialize_comparison
from research_repo_tools.evidence import (
    Evidence,
    Provenance,
    _object,
    _pairs,
    _string,
    _string_pairs,
    compare_provenance,
    deterministic_json,
    fingerprint_files,
    sha256,
)
from research_repo_tools.git_inspect import _resolve_local_commit
from research_repo_tools.host_metadata import capture_host, serialize_host
from research_repo_tools.measurement_checkpoints import GatedCheckpoint
from research_repo_tools.performance_progress import ProgressReporter
from research_repo_tools.process import run_command_live
from research_repo_tools.publication import _inventory, _path, _publication_name
from research_repo_tools.publication_config import _table
from research_repo_tools.release_discovery import _tag_version, normalize_tag
from research_repo_tools.release_pairs import ReleasePair
from research_repo_tools.release_tags import STABLE_TAG
from research_repo_tools.source_exports import CapturedSource, capture_source, export_source
from research_repo_tools.worktrees import apply_snapshot, capture_snapshot, temporary_worktree
lazy from research_repo_tools.common_measurement import CompleteMeasurementPlan
lazy from research_repo_tools.suite_measurement import SuiteMeasurementPlan

__all__ = ["MeasurementConfig", "capture_provenance", "load_measurement", "measure_checkout", "measure_pair", "resolve_revision"]


def _strings(value: object, context: str, *, nonempty: bool = True) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or (nonempty and not value):
        raise ValueError(f"{context} must be an array{' with at least one entry' if nonempty else ''}")
    return tuple(_string(item, context) for item in value)


@dataclass(frozen=True, slots=True)
class MeasurementConfig:
    """The benchmark command, input patterns, collection settings, and comparison policy for a measurement."""

    command: tuple[str, ...]
    sources: tuple[str, ...]
    harness: tuple[str, ...]
    criterion_dir: str = "target/criterion"
    sample: str = "new"
    statistic: Statistic = "median"
    unit: Unit = "ns"
    timeout: int = 7200
    probes: tuple[tuple[str, tuple[str, ...]], ...] = ()
    dependencies: tuple[tuple[str, str], ...] = ()
    context: tuple[tuple[str, str], ...] = ()
    compatible: tuple[str, ...] = ()
    minimum_release: str | None = field(default=None, kw_only=True)
    workloads: tuple[str, ...] = field(default=(), kw_only=True)
    dependency_records: tuple[tuple[str, str], ...] = field(default=(), kw_only=True)

    def __post_init__(self) -> None:
        object.__setattr__(self, "workloads", _strings(self.workloads, "workloads", nonempty=False))
        if self.minimum_release is not None:
            object.__setattr__(self, "minimum_release", normalize_tag(_string(self.minimum_release, "minimum-release")))
        probes = []
        for key, value in _pairs(self.probes, "probe"):
            name = _string(key, "probe name")
            probes.append((name, _strings(value, f"probe {name}")))
        object.__setattr__(self, "probes", tuple(probes))
        object.__setattr__(self, "dependencies", _string_pairs(self.dependencies, "dependency name", "dependency path"))
        records = _string_pairs(self.dependency_records, "package name", "lockfile path")
        object.__setattr__(self, "dependency_records", tuple(sorted(records)))
        entries = []
        for key, value in _pairs(self.context, "context"):
            name = _string(key, "context name")
            entries.append((name, _string(value, f"context {name}")))
        object.__setattr__(self, "context", tuple(entries))
        for name in ("command", "sources", "harness", "compatible"):
            object.__setattr__(self, name, _strings(getattr(self, name), name, nonempty=name != "compatible"))
        _publication_name(self.criterion_dir)
        _publication_name(self.sample)
        if "/" in self.sample:
            raise ValueError("sample must be a single component")
        _statistic(self.statistic)
        _unit(self.unit)
        positive_integer(self.timeout, "measurement timeout")
        reserved = {
            "release",
            "mode",
            "os",
            "architecture",
            "cpu",
            "host",
            "command",
            "source-inventory",
            "harness-inventory",
            "harness-modes",
            "fingerprint-schema",
            "phase",
            "environment",
            "gate-command",
            "gate-status",
            "original-source-sha256",
            "original-source-inventory",
            "discovery-inventory",
            "sampling-policy",
            "measurement-declaration",
            "source-export",
            "saved-sample",
            "workload-inventory",
            "workload-sha256",
            "phase-source-case-sensitive",
        }
        context = dict(self.context)
        if (
            len(context) != len(self.context)
            or context.keys() & reserved
            or any(key.startswith(("tool.", "dependency.", "dependency-record.", "host.")) for key in context)
        ):
            raise ValueError("measurement context duplicates or replaces captured metadata")
        packages = (*self.dependencies, *records)
        if len(dict(self.probes)) != len(self.probes) or len(dict(packages)) != len(packages):
            raise ValueError("measurement probes/dependencies must have unique names")
        for _, path in packages:
            _publication_name(path)
        if self.compatible:
            # Check field names before running any configured commands.
            unknown = Provenance("0" * 40)
            compare_provenance(unknown, unknown, fields=self.compatible)

    def validate_release(self, tag: str) -> None:
        """Reject a label below the configured floor before acquiring new samples."""
        if self.minimum_release is not None and _tag_version(normalize_tag(tag)) < _tag_version(self.minimum_release):
            raise ValueError(f"unsupported measurement release {tag}; requires {self.minimum_release} or newer")


def load_measurement(root: Path, configuration: str) -> MeasurementConfig | CompleteMeasurementPlan | SuiteMeasurementPlan:
    """Read strict measurement TOML; commands are trusted consumer configuration."""
    return _parse_measurement(_path(root.resolve(), configuration).read_bytes())


def _parse_measurement(content: bytes) -> MeasurementConfig | CompleteMeasurementPlan | SuiteMeasurementPlan:
    """Parse exactly the independent declaration bytes captured for validation."""
    document = tomllib.loads(content.decode("utf-8"))
    if type(document.get("schema")) is int and document["schema"] in {5, 6}:
        from research_repo_tools.suite_measurement import parse_suite_plan

        return parse_suite_plan(document)
    if type(document.get("schema")) is int and document["schema"] in (2, 3, 4):
        from research_repo_tools.common_measurement import parse_plan

        return parse_plan(document)
    raw = _table(
        document,
        "measurement",
        {"schema", "command", "sources", "harness"},
        {"criterion-dir", "sample", "statistic", "unit", "timeout", "probes", "dependencies", "context", "compatible", "minimum-release"},
    )
    if type(raw["schema"]) is not int or raw["schema"] != 1:
        raise ValueError("measurement schema must be integer 1")
    timeout = raw.get("timeout", 7200)
    if type(timeout) is not int:
        raise ValueError("measurement timeout must be a positive integer")
    return MeasurementConfig(
        _strings(raw["command"], "command"),
        _strings(raw["sources"], "sources"),
        _strings(raw["harness"], "harness"),
        _string(raw.get("criterion-dir", "target/criterion"), "criterion-dir"),
        _string(raw.get("sample", "new"), "sample"),
        _statistic(raw.get("statistic", "median")),
        _unit(raw.get("unit", "ns")),
        timeout,
        tuple((key, _strings(value, f"probe {key}")) for key, value in _object(raw.get("probes", {}), "probes").items()),
        tuple((key, _string(value, f"dependency {key}")) for key, value in _object(raw.get("dependencies", {}), "dependencies").items()),
        tuple((key, _string(value, f"context {key}")) for key, value in _object(raw.get("context", {}), "context").items()),
        _strings(raw.get("compatible", []), "compatible", nonempty=False),
        minimum_release=_string(raw["minimum-release"], "minimum-release") if "minimum-release" in raw else None,
    )


def resolve_revision(root: Path, reference: str) -> str:
    """Resolve HEAD or an existing local stable tag without fetching."""
    if reference != "HEAD" and STABLE_TAG.fullmatch(reference) is None:
        raise ValueError("measurement reference must be HEAD or a canonical stable tag")
    return _resolve_local_commit(root, reference if reference == "HEAD" else f"refs/tags/{reference}")


class _CargoLock:
    """Resolve individual packages from one snapshot without disclosing package sources."""

    def __init__(self, content: bytes, path: str) -> None:
        packages = tomllib.loads(content.decode("utf-8")).get("package", [])
        if not isinstance(packages, list):
            raise ValueError(f"{path} requires a Cargo package array")
        self.path = path
        self.packages = packages

    def package(self, name: str) -> tuple[str, dict[str, object]]:
        matches = [entry for entry in self.packages if isinstance(entry, dict) and entry.get("name") == name]
        if len(matches) != 1:
            reason = "ambiguous" if matches else "missing"
            raise ValueError(f"{self.path}: {reason} {name} package, expected exactly one record")
        version = _string(matches[0].get("version"), f"{name} dependency version")
        return version, _object(matches[0], f"{name} package")


def capture_provenance(
    root: Path, configuration: MeasurementConfig, tag: str, *, mode: str, env: Mapping[str, str] | None = None, source: CapturedSource | None = None
) -> Provenance:
    """Capture source/harness framing, host identity, exact command and probes."""
    root = root.resolve(strict=True)
    sources, harness = _inventory(root, configuration.sources), _inventory(root, configuration.harness)
    context = dict(configuration.context)
    context.update(
        {
            "release": tag,
            "mode": mode,
            "command": json.dumps(configuration.command, ensure_ascii=False),
            "source-inventory": json.dumps(sources, ensure_ascii=False),
            "harness-inventory": json.dumps(harness, ensure_ascii=False),
            "harness-modes": json.dumps([(name, _path(root, name).stat().st_mode & 0o777) for name in harness]),
            "fingerprint-schema": "research-repo-tools/files/v1",
        }
    )
    if configuration.workloads:
        workloads = _inventory(root, configuration.workloads)
        context["workload-inventory"] = json.dumps(workloads, ensure_ascii=False)
        context["workload-sha256"] = fingerprint_files(root, tuple(map(Path, workloads)))
    host = capture_host(root, probes=configuration.probes, env=env)
    context["host"] = json.dumps(json.loads(serialize_host(host)), ensure_ascii=False, sort_keys=True)
    for key in ("os", "architecture", "cpu"):
        value = getattr(host, key)
        if value is not None:
            context[key] = value
    for key in ("physical_cores", "logical_threads", "memory_bytes"):
        value = getattr(host, key)
        if value is not None:
            context[f"host.{key}"] = str(value)
    for name, result in host.tools:
        if result is None:
            raise ValueError(f"unavailable tool version probe: {name}")
        context[f"tool.{name}"] = json.dumps(result, ensure_ascii=False)
    records = dict(configuration.dependency_records)
    for name, path in (*configuration.dependencies, *configuration.dependency_records):
        content = _path(root, path).read_bytes()
        context[f"dependency.{name}"], package = _CargoLock(content, path).package(name)
        if name in records:
            digest = sha256(deterministic_json(package))
            context[f"dependency-record.{name}"] = digest
            # A local profile describes the checkout without acquiring a phase export.
            if mode == "profiling" and source is None:
                continue
            # A common harness can overlay the current lockfile on the baseline.
            # The effective record must also match the original phase export.
            original = next((data for key, data, _ in source.files if key == path), None) if source is not None else None
            if original is None:
                raise ValueError(f"missing exported lockfile for {name}: {path}")
            if original != content:
                _, exported = _CargoLock(original, path).package(name)
                if sha256(deterministic_json(exported)) != digest:
                    raise ValueError(f"{path}: {name} package record differs from original export before timing")
    if source is not None:
        context["source-export"] = source.provenance()
    return Provenance(
        source.revision if source is not None else resolve_revision(root, "HEAD"),
        fingerprint_files(root, tuple(map(Path, sources))),
        fingerprint_files(root, tuple(map(Path, harness))),
        tuple(context.items()),
    )


def measure_checkout(root: Path, configuration: MeasurementConfig, tag: str, *, mode: str, source: CapturedSource | None = None) -> tuple[Sample, Provenance]:
    """Run the configured command live and reject source changes during measurement.

    Use a fresh isolated checkout. The selected sample must not already exist,
    preventing stale Criterion rows from being mixed with this measurement.
    This operation executes trusted consumer code and needs no write credentials.
    """
    configuration.validate_release(tag)
    root = root.resolve(strict=True)
    criterion = root / configuration.criterion_dir
    for ancestor in (criterion, *criterion.parents):
        if ancestor.is_relative_to(root) and (ancestor.is_symlink() or ancestor.is_junction()):
            raise ValueError("Criterion output path contains a symlink or junction")
    if criterion.exists() and collect_sample(criterion, configuration.sample, statistic=configuration.statistic, unit=configuration.unit).estimates:
        raise ValueError("measurement sample already exists; use a fresh isolated checkout")
    before = capture_provenance(root, configuration, tag, mode=mode, source=source)
    print(f"Measuring {tag}; live benchmark output follows", flush=True)
    run_command_live(configuration.command[0], configuration.command[1:], cwd=root, timeout=configuration.timeout)
    sample = collect_sample(criterion, configuration.sample, statistic=configuration.statistic, unit=configuration.unit)
    if not sample.estimates:
        raise ValueError(f"measurement produced no estimates for sample {configuration.sample}")
    after = capture_provenance(root, configuration, tag, mode=mode, source=source)
    if before != after:
        raise ValueError("measurement inputs or host/tool identity changed while the benchmark ran")
    return sample, before


def _measurement_backend(configuration: MeasurementConfig | CompleteMeasurementPlan | SuiteMeasurementPlan, backend: str | None) -> str:
    """Resolve an omitted backend and require explicit selections to agree with the plan."""
    if backend is None:
        backend = "worktree" if isinstance(configuration, MeasurementConfig) else configuration.backend
    if backend not in {"export", "worktree"}:
        raise ValueError("source backend must be export or worktree")
    if not isinstance(configuration, MeasurementConfig) and backend != configuration.backend:
        raise ValueError("backend must match the acquisition declaration")
    return backend


def measure_pair(
    root: Path,
    configuration: MeasurementConfig | CompleteMeasurementPlan | SuiteMeasurementPlan,
    pair: ReleasePair,
    *,
    working_tree: bool = False,
    allow_git_mutations: bool = False,
    backend: str | None = None,
    verify: Callable[[], None] | None = None,
    checkpoint: Path | GatedCheckpoint | None = None,
    resume: bool = False,
    progress: ProgressReporter | None = None,
) -> Evidence:
    """Measure two isolated sources and return shared retained evidence.

    Working-tree measurement uses a captured HEAD patch and nonignored new
    files. Tagged comparisons never fetch absent tags. Failure leaves no
    published evidence; cleanup failures retain recovery checkouts.
    """
    selected_backend = _measurement_backend(configuration, backend)
    if selected_backend == "worktree" and not allow_git_mutations:
        raise ValueError("measure requires --allow-git-mutations for isolated worktree lifecycle")
    from research_repo_tools.suite_measurement import measure_suites

    if isinstance(configuration, SuiteMeasurementPlan):
        return measure_suites(root, configuration, pair, working_tree=working_tree, checkpoint=checkpoint, resume=resume, progress=progress, verify=verify)
    if checkpoint is not None or resume:
        raise ValueError("checkpoint/resume requires measurement schema 5 or 6")
    settings = configuration if isinstance(configuration, MeasurementConfig) else configuration.measurement
    settings.validate_release(pair.baseline)
    settings.validate_release(pair.current)
    root = root.resolve(strict=True)
    snapshot = None
    parent = Path(tempfile.mkdtemp(prefix="research-measurement-")).resolve()
    measurement_error = None
    try:
        with ExitStack() as stack:
            captures = None
            if selected_backend == "export":
                captures = {
                    "baseline": capture_source(root, pair.baseline),
                    "current": capture_source(root, "HEAD" if working_tree else pair.current, working_tree=working_tree),
                }
                baseline = stack.enter_context(export_source(captures["baseline"], parent / "baseline"))
                current = stack.enter_context(export_source(captures["current"], parent / "current"))
            else:
                baseline_revision = resolve_revision(root, pair.baseline)
                snapshot = capture_snapshot(root) if working_tree else None
                current_revision = snapshot.revision if snapshot else resolve_revision(root, "HEAD" if working_tree else pair.current)
                baseline = stack.enter_context(temporary_worktree(root, parent / "baseline", baseline_revision, allow_git_mutations=True))
                current = stack.enter_context(temporary_worktree(root, parent / "current", current_revision, allow_git_mutations=True))
                if snapshot:
                    apply_snapshot(current, snapshot)
            if isinstance(configuration, MeasurementConfig):
                baseline_sample, baseline_source = measure_checkout(
                    baseline, configuration, pair.baseline, mode="tag", source=captures["baseline"] if captures is not None else None
                )
                current_sample, current_source = measure_checkout(
                    current,
                    configuration,
                    pair.current,
                    mode="working-tree" if working_tree else "tag",
                    source=captures["current"] if captures is not None else None,
                )
                if pair.current == pair.baseline and baseline_source.source_sha256 == current_source.source_sha256:
                    raise ValueError("same-release comparisons require distinct source identities")
                if configuration.compatible:
                    compatibility = compare_provenance(baseline_source, current_source, fields=configuration.compatible)
                    if not compatibility.compatible:
                        raise ValueError(f"required benchmark provenance differs or is unknown: {compatibility.differences}")
                comparison = compare_samples(baseline_sample, current_sample)
                if not comparison.comparisons:
                    raise ValueError("measurements have no common benchmark rows")
                retained = Evidence(serialize_comparison(comparison), COMPARISON_SCHEMA, (("baseline", baseline_source), ("current", current_source)))
            else:
                from research_repo_tools.common_measurement import measure_prepared_pair

                retained = measure_prepared_pair(
                    baseline, current, configuration, pair, working_tree=working_tree, captured_sources=captures, verify=verify, progress=progress
                )
            if captures is not None:
                for capture in captures.values():
                    capture.verify()
        if snapshot and snapshot != capture_snapshot(root):
            raise ValueError("source working tree changed while measurement ran; no evidence published")
        if verify is not None:
            verify()
        return retained
    except BaseException as error:
        measurement_error = error
        raise
    finally:
        # Never erase recovery checkouts when Git removal failed.
        try:
            if not any(parent.iterdir()):
                parent.rmdir()
        except BaseException as error:
            error.add_note(f"measurement workspace cleanup failed at {parent}; inspect before removing")
            if measurement_error is not None:
                raise BaseExceptionGroup("measurement and workspace cleanup failed", [measurement_error, error]) from None
            raise
