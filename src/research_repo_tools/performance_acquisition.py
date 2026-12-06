"""Acquisition and retained outputs shared by direct and prepared measurement."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from research_repo_tools.benchmark_series import SeriesBaseline, SeriesPair, select_series
from research_repo_tools.evidence import publish_evidence
from research_repo_tools.files import _validate_distinct_paths
from research_repo_tools.measurement import MeasurementConfig, _measurement_backend, load_measurement, measure_pair
from research_repo_tools.measurement_checkpoints import GatedCheckpoint
from research_repo_tools.performance_progress import ProgressReporter
from research_repo_tools.performance_reports import render_report
from research_repo_tools.publication import _inventory, _path
from research_repo_tools.release_discovery import require_first_release_history
from research_repo_tools.release_pairs import FirstRelease, ReleasePair
from research_repo_tools.suite_measurement import SuiteMeasurementPlan, _measure_suites

__all__ = ["measure_and_retain"]


def measure_and_retain(
    root: Path,
    configuration_path: str,
    pair: ReleasePair | FirstRelease | SeriesBaseline,
    *,
    payload: str,
    manifest: str,
    report: str | None = None,
    working_tree: bool = False,
    allow_git_mutations: bool = False,
    backend: str | None = None,
    verify: Callable[[], None] | None = None,
    checkpoint: str | None = None,
    correctness_sha256: str | None = None,
    resume: bool = False,
    progress: ProgressReporter | None = None,
    read_release: Callable[[str], object] | None = None,
) -> None:
    """Acquire with controller/ref freshness checks and atomically retain outputs."""
    root = root.resolve(strict=True)
    reporter = ProgressReporter() if progress is None else progress
    configuration_bytes = _path(root, configuration_path).read_bytes()
    configuration = load_measurement(root, configuration_path)
    selected_backend = _measurement_backend(configuration, backend)

    def verify_history() -> None:
        if isinstance(pair, (SeriesBaseline, SeriesPair)):
            if read_release is None or not isinstance(configuration, SuiteMeasurementPlan) or configuration.benchmark_series is None:
                raise ValueError("series acquisition requires a history reader and declared series")
            if not working_tree or (isinstance(pair, SeriesBaseline) != (configuration.schedule is None)):
                raise ValueError("series acquisition must use the prepared working tree and matching trial policy")
            if select_series(root, configuration_path, configuration, pair.current, read_release) != pair:
                raise ValueError("series history changed after preparation")
        elif isinstance(pair, FirstRelease):
            assert read_release is not None
            require_first_release_history(read_release)

    if isinstance(pair, FirstRelease):
        if read_release is None or not isinstance(configuration, SuiteMeasurementPlan) or configuration.schedule is not None or not working_tree:
            raise ValueError("first release requires a release history reader and an unscheduled working-tree suite declaration")
    elif read_release is not None and not isinstance(pair, (SeriesBaseline, SeriesPair)):
        raise ValueError("first-release history reader is only used for a first release")
    verify_history()
    if isinstance(configuration, SuiteMeasurementPlan) and configuration_path in configuration.outputs:
        raise ValueError("measurement declaration cannot be an output exception")
    if selected_backend == "worktree" and not allow_git_mutations:
        raise ValueError("measure requires --allow-git-mutations for the worktree backend")
    from research_repo_tools.source_exports import _files, capture_source

    settings_config = configuration if isinstance(configuration, MeasurementConfig) else configuration.measurement
    if not isinstance(configuration, SuiteMeasurementPlan) and isinstance(pair, ReleasePair):
        settings_config.validate_release(pair.baseline)
        settings_config.validate_release(pair.current)
    controller_patterns = (
        () if isinstance(configuration, SuiteMeasurementPlan) else (*settings_config.sources, *settings_config.harness, *settings_config.workloads)
    )
    controller = _files(root, _inventory(root, controller_patterns)) if not isinstance(configuration, MeasurementConfig) and configuration.schema == 4 else None

    from research_repo_tools.host_metadata import capture_host

    controller_host = capture_host(root, probes=settings_config.probes) if controller is not None else None
    captured_references = (
        {
            **({"baseline": capture_source(root, pair.baseline)} if isinstance(pair, ReleasePair) else {}),
            # Acquisition verifies full working-tree receipts before returning.
            # Publication rechecks refs and declared inputs, not staged outputs.
            "current": capture_source(
                root, "HEAD" if working_tree else pair.current, working_tree=working_tree and isinstance(configuration, SuiteMeasurementPlan)
            ),
        }
        if controller is not None or isinstance(configuration, SuiteMeasurementPlan)
        else {}
    )

    def verify_controller() -> None:
        if verify is not None:
            verify()
        if _path(root, configuration_path).read_bytes() != configuration_bytes:
            raise ValueError("measurement declaration changed")
        if controller is not None:
            if _files(root, _inventory(root, controller_patterns)) != controller:
                raise ValueError("declared measurement inputs changed")
            if capture_host(root, probes=settings_config.probes) != controller_host:
                raise ValueError("controller host/tool identity changed")
        for captured in captured_references.values():
            captured.verify()

    verify_controller()
    checkpoint_path = _path(root, checkpoint, directory=True) if checkpoint not in (None, "") else None
    targets = tuple(_path(root, name) for name in (payload, manifest, *([report] if report not in (None, "") else [])))
    if checkpoint_path is not None:
        targets = (*targets, checkpoint_path)
    protected = tuple(dict.fromkeys((configuration_path, *_inventory(root, controller_patterns))))
    _validate_distinct_paths((*targets, *(_path(root, name) for name in protected)))
    if isinstance(configuration, SuiteMeasurementPlan):
        # Historical inputs need not coexist in the controller checkout, or
        # even use the same path kinds/spellings across independently valid trees.
        for capture in captured_references.values():
            _validate_distinct_paths((*targets, *(root / name for name, _, _ in capture.files)))
    journal = GatedCheckpoint(checkpoint_path, correctness_sha256) if checkpoint_path is not None and correctness_sha256 is not None else checkpoint_path
    if not isinstance(pair, ReleasePair):
        assert isinstance(configuration, SuiteMeasurementPlan) and read_release is not None
        retained = _measure_suites(root, configuration, pair, working_tree=True, checkpoint=journal, resume=resume, progress=reporter, verify=verify_controller)
    else:
        retained = measure_pair(
            root,
            configuration,
            pair,
            working_tree=working_tree,
            allow_git_mutations=allow_git_mutations,
            backend=backend,
            verify=verify_controller,
            checkpoint=journal,
            resume=resume,
            progress=reporter,
        )
    verify_history()
    reports = {}
    if correctness_sha256 is not None:
        retained = replace(retained, correctness_sha256=correctness_sha256)
    if report not in (None, ""):
        from research_repo_tools.complete_runs import RUN_SCHEMAS, render_run

        if retained.payload_schema in RUN_SCHEMAS:
            reports[_path(root, report)] = render_run(retained, report_path=report, payload_path=payload, manifest_path=manifest)
        else:
            reports[_path(root, report)] = render_report(retained)
    with reporter.stage("retention"):
        publish_evidence(retained, _path(root, payload), _path(root, manifest), reports=reports, verify=verify_controller)
