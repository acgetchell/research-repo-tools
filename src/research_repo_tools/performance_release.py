"""Independent preparation, measurement retention, and document publication."""

import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Literal, cast

from research_repo_tools.benchmark_series import SeriesBaseline, SeriesHistory, SeriesPair, select_series
from research_repo_tools.evidence import Provenance, _load_json, _object, _string, deterministic_json, sha256
from research_repo_tools.files import _validate_distinct_paths, replace_many
from research_repo_tools.git_inspect import _local_tag_exists
from research_repo_tools.measurement import MeasurementConfig, load_measurement, resolve_revision
from research_repo_tools.performance_progress import ProgressReporter
from research_repo_tools.process import run_git_bytes
from research_repo_tools.publication import PublicationPlan, _path, _publication_name
from research_repo_tools.publication_config import _load_publication, _table
from research_repo_tools.release_assets import _repository
from research_repo_tools.release_discovery import _tag_version
from research_repo_tools.release_metadata import read_package_info
from research_repo_tools.release_pairs import ExplicitPair, PairMode, PairSelection, ReleaseOrder, ReleasePair, parse_pair_selection, resolve_pair
from research_repo_tools.releases import published_releases
from research_repo_tools.suite_measurement import SuiteMeasurementPlan

__all__ = [
    "PerformanceRelease",
    "Preparation",
    "load_performance_release",
    "load_preparation",
    "load_readme_plan",
    "measure_release",
    "parse_preparation",
    "prepare_performance",
    "select_measurement_pair",
    "serialize_preparation",
]

PREPARATION_SCHEMA = "research-repo-tools/performance-preparation/v1"
SERIES_PREPARATION_SCHEMA = "research-repo-tools/performance-preparation/v2"


@dataclass(frozen=True, slots=True)
class PerformanceRelease:
    """Consumer configuration for choosing releases, collecting measurements, and publishing their report."""

    repository: str
    measurement: str
    report: str
    publication: str
    preparation: str
    payload: str
    manifest: str
    selection: ExplicitPair | Literal["infer-release", "current-vs-latest"] = "infer-release"
    order: ReleaseOrder = "published"
    correctness: str | None = None

    def __post_init__(self) -> None:
        _repository(self.repository)
        for name in ("measurement", "report", "publication", "preparation", "payload", "manifest"):
            _publication_name(getattr(self, name))
        if self.correctness is not None:
            _publication_name(self.correctness)
        if (not isinstance(self.selection, ExplicitPair) and self.selection not in ("infer-release", "current-vs-latest")) or self.order not in (
            "published",
            "version",
        ):
            raise ValueError("invalid performance release mode/order")

    @property
    def mode(self) -> PairMode:
        """The selection tag recorded in preparation receipts."""
        return "explicit" if isinstance(self.selection, ExplicitPair) else self.selection

    def verify_paths(self, root: Path, *, configuration: str | None = None, checkpoint: str | None = None) -> None:
        """Reject aliases even when settings were constructed through Python."""
        names = (configuration, self.measurement, self.report, self.publication, self.correctness, self.preparation, self.payload, self.manifest)
        paths = [_path(root, name) for name in names if name is not None]
        if self.correctness is not None:
            from research_repo_tools.validation import _RELEASE_TEST_RECEIPTS

            paths.extend(_path(root, name) for name in _RELEASE_TEST_RECEIPTS.values())
            if checkpoint is not None:
                paths.append(_path(root, checkpoint, directory=True))
        _validate_distinct_paths(paths)
        if self.correctness is not None:
            from research_repo_tools.validation import check_release_test_outputs

            writes: tuple[str, ...] = (self.preparation, self.payload, self.manifest)
            entries = ()
            if checkpoint is not None:
                from research_repo_tools.measurement_checkpoints import _checkpoint_entries

                writes += (checkpoint,)
                plan = load_measurement(root, self.measurement)
                if isinstance(plan, SuiteMeasurementPlan):
                    entries = tuple(root / checkpoint / name for name in _checkpoint_entries(plan._checkpoint_units(), events=plan.schedule is not None))
            check_release_test_outputs(root, self.correctness, tuple(root / name for name in writes), checkpoint_entries=entries)


def load_performance_release(root: Path, configuration: str) -> PerformanceRelease:
    """Load one schema-1 declaration for the three independently retriable stages."""
    root = root.resolve(strict=True)
    raw = _table(
        tomllib.loads(_path(root, configuration).read_bytes().decode("utf-8")),
        "performance release",
        {"schema", "repository", "measurement", "report", "publication", "preparation", "payload", "manifest"},
        {"mode", "order", "current", "baseline", "correctness"},
    )
    schema = raw.pop("schema")
    if type(schema) is not int or schema != 1:
        raise ValueError("performance release schema must be integer 1")
    # Check the value before constructing the typed caller-facing declaration.
    values = {name: _string(value, name) for name, value in raw.items()}
    selection = parse_pair_selection(values.get("mode", "infer-release"), current=values.get("current"), baseline=values.get("baseline"))
    if selection == "published-latest":
        raise ValueError("invalid performance release mode/order")
    result = PerformanceRelease(
        repository=values["repository"],
        measurement=values["measurement"],
        report=values["report"],
        publication=values["publication"],
        preparation=values["preparation"],
        payload=values["payload"],
        manifest=values["manifest"],
        selection=selection,
        order=cast(ReleaseOrder, values.get("order", "published")),
        correctness=values.get("correctness"),
    )
    result.verify_paths(root, configuration=configuration)
    return result


def select_measurement_pair(
    root: Path,
    configuration: str,
    *,
    repository: str | None = None,
    selection: PairSelection = "infer-release",
    order: ReleaseOrder = "published",
) -> tuple[ReleasePair | SeriesBaseline, bool]:
    """Select from package metadata and publication order, without measuring/fetching."""
    root = root.resolve(strict=True)
    if not isinstance(selection, ExplicitPair) and selection not in ("infer-release", "current-vs-latest", "published-latest"):
        raise ValueError(f"unknown release pair mode: {selection}")
    measurement = load_measurement(root, configuration)
    package_tag = "v" + read_package_info(root).version
    if isinstance(measurement, SuiteMeasurementPlan) and measurement.benchmark_series is not None:
        if repository in (None, "") or selection != "infer-release" or order != "version":
            raise ValueError("series selection requires a repository, infer-release mode and numeric version order")
        series = select_series(root, configuration, measurement, package_tag, _series_reader(repository))
        if isinstance(series, SeriesBaseline) != (measurement.schedule is None):
            raise ValueError("initial series baseline requires an unscheduled plan; an existing compatible predecessor requires a paired schedule")
        return series, True
    releases = () if isinstance(selection, ExplicitPair) else published_releases(root, repository=repository)
    pair = resolve_pair(selection, package_tag=package_tag, releases=releases, order=order)
    policy = measurement if isinstance(measurement, (MeasurementConfig, SuiteMeasurementPlan)) else measurement.measurement
    policy.validate_release(pair.current)
    policy.validate_release(pair.baseline)
    working_tree = selection == "current-vs-latest" or (selection == "infer-release" and not any(item.tag == pair.current for item in releases))
    return pair, working_tree


@dataclass(frozen=True, slots=True)
class Preparation:
    """A release pair and its source revisions bound to the selected measurement declaration."""

    repository: str
    measurement: str
    measurement_sha256: str
    package_version: str
    pair: ReleasePair | SeriesBaseline
    current_revision: str
    baseline_revision: str | None
    working_tree: bool
    mode: PairMode = "infer-release"
    order: ReleaseOrder = "published"

    def __post_init__(self) -> None:
        _repository(self.repository)
        _publication_name(self.measurement)
        if not isinstance(self.measurement_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", self.measurement_sha256) is None:
            raise ValueError("preparation requires the measurement declaration SHA-256")
        if not isinstance(self.package_version, str) or re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", self.package_version) is None:
            raise ValueError("preparation requires a stable package version")
        if not isinstance(self.pair, (ReleasePair, SeriesBaseline)) or type(self.working_tree) is not bool:
            raise ValueError("preparation requires a release pair and boolean working-tree policy")
        Provenance(self.current_revision)
        if isinstance(self.pair, (SeriesPair, SeriesBaseline)):
            if self.mode != "infer-release" or self.order != "version" or not self.working_tree or self.pair.history.declaration != self.measurement:
                raise ValueError("series preparation requires a prospective inferred release and its original declaration")
            previous = self.pair.history.predecessor
            if isinstance(self.pair, SeriesPair):
                if self.pair.history.current_only:
                    raise ValueError("current-only series preparation cannot include a baseline")
                if previous != (self.pair.baseline, self.baseline_revision):
                    raise ValueError("series predecessor differs from prepared baseline")
            elif not self.pair.history.current_only or self.baseline_revision is not None:
                raise ValueError("current-only series preparation cannot include a baseline revision")
        if isinstance(self.pair, ReleasePair):
            if self.baseline_revision is None:
                raise ValueError("paired preparation requires a baseline revision")
            Provenance(self.baseline_revision)
        if self.mode not in ("infer-release", "explicit", "current-vs-latest") or self.order not in ("published", "version"):
            raise ValueError("invalid preparation selection mode/order")
        if (self.mode == "explicit" and self.working_tree) or (self.mode == "current-vs-latest" and not self.working_tree):
            raise ValueError("preparation source mode disagrees with selection")
        if self.mode != "explicit" and self.pair.current != "v" + self.package_version:
            raise ValueError("preparation current label must match the selected package")
        if isinstance(self.pair, ReleasePair) and self.mode != "current-vs-latest" and self.pair.current == self.pair.baseline:
            raise ValueError("release preparation requires distinct releases")
        if (
            isinstance(self.pair, ReleasePair)
            and self.mode == "infer-release"
            and self.working_tree
            and _tag_version(self.pair.current) <= _tag_version(self.pair.baseline)
        ):
            raise ValueError("prospective preparation must be newer than its baseline")

    @property
    def identities(self) -> dict[str, tuple[str, str]]:
        """Return the asserted release tag and revision for each phase."""
        phases = {"current": (self.pair.current, self.current_revision)}
        if isinstance(self.pair, ReleasePair):
            assert self.baseline_revision is not None
            phases["baseline"] = (self.pair.baseline, self.baseline_revision)
        return phases

    def verify(self, root: Path) -> None:
        """Recheck local source assertions and declaration, without provider queries."""
        root = root.resolve(strict=True)
        if read_package_info(root).version != self.package_version or sha256(_path(root, self.measurement).read_bytes()) != self.measurement_sha256:
            raise ValueError("stale preparation: package or measurement declaration changed; prepare again")
        for phase, (tag, revision) in self.identities.items():
            reference = "HEAD" if self.working_tree and phase == "current" else tag
            if resolve_revision(root, reference) != revision:
                raise ValueError(f"stale preparation: {reference} moved; prepare again")
        if self.working_tree and self.mode == "infer-release":
            if _local_tag_exists(root, self.pair.current) and resolve_revision(root, self.pair.current) != self.current_revision:
                raise ValueError("stale preparation: prospective tag differs from captured HEAD")


def serialize_preparation(record: Preparation) -> bytes:
    """Encode a release pair, measurement identity, and preparation options as deterministic JSON."""
    return deterministic_json(
        {
            "schema": PREPARATION_SCHEMA if not isinstance(record.pair, (SeriesPair, SeriesBaseline)) else SERIES_PREPARATION_SCHEMA,
            **({"series_selection": record.pair.history.document()} if isinstance(record.pair, (SeriesPair, SeriesBaseline)) else {}),
            "repository": record.repository,
            "measurement": record.measurement,
            "measurement_sha256": record.measurement_sha256,
            "package_version": record.package_version,
            "working_tree": record.working_tree,
            "mode": record.mode,
            "order": record.order,
            **{phase: {"release": release, "revision": revision} for phase, (release, revision) in record.identities.items()},
        }
    )


def parse_preparation(payload: bytes) -> Preparation:
    """Read the independently prepared release identities and retained measurement checksum."""
    raw = _object(_load_json(payload, "performance preparation"), "performance preparation")
    fields = {"schema", "repository", "measurement", "measurement_sha256", "package_version", "working_tree", "current", "baseline", "mode", "order"}
    history = None
    if raw.get("schema") == SERIES_PREPARATION_SCHEMA:
        history = SeriesHistory.parse(raw.get("series_selection"))
        fields.add("series_selection")
        if history.current_only:
            fields.remove("baseline")
    elif raw.get("schema") != PREPARATION_SCHEMA:
        raise ValueError("unsupported performance preparation schema; prepare a new record")
    _object(raw, "performance preparation", fields)
    phases = {phase: _object(raw[phase], phase, {"release", "revision"}) for phase in ("current", "baseline") if phase in fields}
    current = _string(phases["current"]["release"], "current")
    baseline = _string(phases["baseline"]["release"], "baseline") if "baseline" in phases else None
    pair: ReleasePair | SeriesBaseline
    if history is None:
        assert baseline is not None
        pair = ReleasePair(current, baseline)
    else:
        pair = SeriesPair(current, baseline, history) if baseline is not None else SeriesBaseline(current, history)
    return Preparation(
        _string(raw["repository"], "repository"),
        _string(raw["measurement"], "measurement"),
        _string(raw["measurement_sha256"], "measurement_sha256"),
        _string(raw["package_version"], "package_version"),
        pair,
        _string(phases["current"]["revision"], "revision"),
        _string(phases["baseline"]["revision"], "revision") if "baseline" in phases else None,
        cast(bool, raw["working_tree"]),
        cast(PairMode, _string(raw["mode"], "mode")),
        cast(ReleaseOrder, _string(raw["order"], "order")),
    )


def _scratch(root: Path, name: str) -> Path:
    path = _path(root, name)
    tracked = run_git_bytes(["--no-pager", "ls-files", "-z", "--", name], cwd=root).stdout
    ignored = run_git_bytes(["--no-pager", "check-ignore", "--quiet", "--", name], cwd=root, check=False)
    if tracked or ignored.returncode != 0:
        raise ValueError(f"preparation must use untracked ignored scratch storage: {name}")
    return path


def load_preparation(root: Path, settings: PerformanceRelease) -> Preparation:
    """Load the prepared identities for every measured phase and verify local freshness."""
    root = root.resolve(strict=True)
    settings.verify_paths(root)
    record = parse_preparation(_scratch(root, settings.preparation).read_bytes())
    if (record.repository, record.measurement) != (settings.repository, settings.measurement):
        raise ValueError("preparation belongs to a different repository or measurement declaration")
    if (record.mode, record.order) != (settings.mode, settings.order):
        raise ValueError("preparation selection policy changed; prepare again")
    if isinstance(settings.selection, ExplicitPair) and record.pair != ReleasePair(settings.selection.current, settings.selection.baseline):
        raise ValueError("preparation differs from the explicit release pair")
    record.verify(root)
    return record


def _acquisition_owner(root: Path, settings: PerformanceRelease, owner: Path | None) -> Path:
    from research_repo_tools.release_backup import acquisition_directory

    tag = settings.selection.current if isinstance(settings.selection, ExplicitPair) else "v" + read_package_info(root).version
    return acquisition_directory(root, settings.repository, tag, owner)


def _acquisition_settings(
    root: Path, settings: PerformanceRelease | str, *, checkpoint: str | None, release_checks: bool, dependencies: tuple[str, ...]
) -> PerformanceRelease:
    if release_checks:
        from research_repo_tools.dependency_provenance import check_release_dependencies

        check_release_dependencies(root, packages=dependencies)
    if isinstance(settings, str):
        settings = load_performance_release(root, settings)
    settings.verify_paths(root, checkpoint=checkpoint)
    return settings


def prepare_performance(
    root: Path,
    settings: PerformanceRelease | str,
    *,
    fetch_tags: bool = False,
    allow_git_mutations: bool = False,
    release_intent: bool = False,
    dependencies: tuple[str, ...] = (),
    owner: Path | None = None,
    checkpoint: str | None = None,
) -> Preparation:
    """Atomically retain independently resolved assertions; never measure or publish.

    Tag fetching is opt-in and additionally requires explicit Git-mutation
    authorization. A failed fetch can affect refs but never replaces the record.
    With release intent, dependencies supplements the checkout's manifest policy
    with selections from standalone controller configuration.
    """
    root = root.resolve(strict=True)
    release_checks = release_intent or owner is not None
    settings = _acquisition_settings(root, settings, checkpoint=checkpoint, release_checks=release_checks, dependencies=dependencies)
    if release_checks or checkpoint is not None:
        existing = [_path(root, name) for name in (settings.payload, settings.manifest)]
        existing.append(_acquisition_owner(root, settings, owner))
        if checkpoint is not None:
            existing.append(_path(root, checkpoint, directory=True))
        if retained := next((path for path in existing if path.exists()), None):
            raise ValueError(f"existing acquisition at {retained}; preserve the preparation and resume or capture the original")
    if fetch_tags and not allow_git_mutations:
        raise ValueError("fetching tags requires --allow-git-mutations; omit --fetch-tags to use reviewed local tags")
    destination = _scratch(root, settings.preparation)
    if destination.exists():
        parse_preparation(destination.read_bytes())
    if fetch_tags:
        run_git_bytes(["fetch", "--tags", "--no-write-fetch-head", "--", f"https://github.com/{settings.repository}.git"], cwd=root, timeout=600)
    declaration = _path(root, settings.measurement).read_bytes()
    pair, working_tree = select_measurement_pair(
        root,
        settings.measurement,
        repository=settings.repository,
        selection=settings.selection,
        order=settings.order,
    )
    record = Preparation(
        settings.repository,
        settings.measurement,
        sha256(declaration),
        read_package_info(root).version,
        pair,
        resolve_revision(root, "HEAD" if working_tree else pair.current),
        resolve_revision(root, pair.baseline) if isinstance(pair, ReleasePair) else None,
        working_tree,
        settings.mode,
        settings.order,
    )
    record.verify(root)
    replace_many({destination: serialize_preparation(record)}, verify=lambda: record.verify(root))
    return record


def load_readme_plan(
    root: Path, settings: PerformanceRelease, *, identities: Mapping[str, tuple[str, str]] | None = None, crate_archives: Mapping[str, str] | None = None
) -> PublicationPlan:
    """Plan only README/figure publication from retained evidence; never acquire it."""
    root = root.resolve(strict=True)
    record = None if identities is not None else load_preparation(root, settings)
    expected = record.identities if record is not None else identities
    plan = _load_publication(root, settings.publication, identities=expected, require_all_phases=True, crate_archives=crate_archives)
    plan = _protect_publication(root, settings.correctness, plan)
    if record is None:
        return plan
    original = _path(root, settings.preparation).read_bytes()
    if parse_preparation(original) != record:
        raise ValueError("preparation changed while planning README publication")
    _validate_distinct_paths(tuple(_path(root, name) for name in (settings.preparation, settings.measurement, *(name for name, _ in plan.outputs))))
    originals = dict(plan.originals)
    for name, value in ((settings.preparation, original), (settings.measurement, _path(root, settings.measurement).read_bytes())):
        if name in originals and originals[name] != value:
            raise ValueError("preparation inputs changed while planning publication")
        originals[name] = value
    record.verify(root)
    return replace(
        plan,
        originals=tuple(originals.items()),
        preparation_checks=(*plan.preparation_checks, settings.preparation),
    )


def _protect_publication(root: Path, correctness: str | None, plan: PublicationPlan, *, evidence_files: tuple[str, str] | None = None) -> PublicationPlan:
    """Protect correctness inputs and bind report promotion to the checks recorded at acquisition."""
    originals = dict(plan.originals)
    if correctness is not None:
        from research_repo_tools.validation import check_release_test_outputs

        declaration = check_release_test_outputs(root, correctness, tuple(_path(root, name) for name, _ in plan.outputs))
        if originals.setdefault(correctness, declaration) != declaration:
            raise ValueError("correctness declaration changed while planning publication")
        plan = replace(plan, originals=tuple(originals.items()))
    if evidence_files is not None:
        from research_repo_tools.evidence import parse_evidence
        from research_repo_tools.validation import verify_acquired_correctness

        payload, manifest = (originals[name] for name in evidence_files)
        if payload is None or manifest is None:
            raise ValueError("release promotion requires the retained payload and manifest")
        identity = parse_evidence(payload, manifest).correctness_sha256
        if (correctness is None) != (identity is None):
            raise ValueError("release correctness declaration and retained measurement evidence must both identify the acquisition gates")
        if correctness is not None and identity is not None:
            verify_acquired_correctness(root, correctness, identity)
            plan = replace(plan, correctness_check=(correctness, identity))
    return plan


def _release_report_plan(root: Path, settings: PerformanceRelease) -> PublicationPlan:
    """Plan offline promotion of the declared raw evidence with the release's output protections."""
    from research_repo_tools.performance_reports import load_report_plan

    plan = load_report_plan(root, settings.report, payload=settings.payload, manifest=settings.manifest)
    return _protect_publication(root, settings.correctness, plan, evidence_files=(settings.payload, settings.manifest))


def measure_release(
    root: Path,
    settings: PerformanceRelease | str,
    *,
    allow_git_mutations: bool = False,
    checkpoint: str | None = None,
    resume: bool = False,
    progress: ProgressReporter | None = None,
    before_promotion: Callable[[], None] | None = None,
    release_intent: bool = False,
    dependencies: tuple[str, ...] = (),
    owner: Path | None = None,
) -> tuple[Path, ...]:
    """Measure a prepared pair, retain the raw evidence, then promote its report.

    before_promotion runs after retention, before any report writes, allowing the
    trusted acquisition owner to freeze candidate/publication handoffs. A hook
    failure preserves raw evidence and prevents promotion. Never retry this
    acquisition function solely to retry handoff capture or report publication.
    Supply owner for the shared local candidate handoff. It must be a new
    directory outside the checkout. Recover existing evidence with the capture
    command instead of acquiring again.
    A report failure preserves successful raw acquisition. Retry promotion with
    the retained paths; README publication is an independent later operation.
    With release intent, dependencies supplements the checkout's manifest policy
    with selections from standalone controller configuration.
    """
    from research_repo_tools.performance_acquisition import measure_and_retain
    from research_repo_tools.publication import publish_publication

    root = root.resolve(strict=True)
    release_checks = release_intent or owner is not None
    settings = _acquisition_settings(root, settings, checkpoint=checkpoint, release_checks=release_checks, dependencies=dependencies)
    if release_checks:
        owner = _acquisition_owner(root, settings, owner)
    if owner is not None:
        from research_repo_tools.report_inventory import report_configuration
        from research_repo_tools.suite_measurement import SuiteMeasurementPlan

        if before_promotion is not None:
            raise ValueError("choose the shared owner handoff or a custom before-promotion hook")
        if owner.exists() or any(_path(root, name).exists() for name in (settings.payload, settings.manifest)):
            raise ValueError("owner or retained scratch evidence already exists; use performance capture to recover it")
        if checkpoint is not None and not resume and _path(root, checkpoint, directory=True).exists():
            raise ValueError("checkpoint already exists; resume the original acquisition with --resume")
        measurement = load_measurement(root, settings.measurement)
        _, report = report_configuration(root, settings.report)
        if (
            not isinstance(measurement, SuiteMeasurementPlan)
            or (measurement.schedule is None and measurement.benchmark_series is None)
            or type(report["schema"]) is not int
            or report["schema"] != 2
        ):
            raise ValueError("candidate capture requires a scheduled suite or a declared series baseline and a schema-2 complete-run report")
        for suite in measurement.suites:
            context = dict(suite.measurement.measurement.context)
            if (context.get("repository"), context.get("acquisition-owner")) != (settings.repository, "local"):
                raise ValueError("candidate suite must declare its repository and local acquisition owner")
    record = load_preparation(root, settings)
    if isinstance(record.pair, (SeriesPair, SeriesBaseline)) and owner is None:
        raise ValueError("series release acquisition requires an external --owner handoff")
    verify_correctness = None
    correctness_sha256 = None
    if settings.correctness is not None:
        from research_repo_tools.validation import _passed_release_tests

        if not record.working_tree:
            from research_repo_tools.release_assets import _require_local_checkout

            _require_local_checkout(root, record.current_revision)
        verify_correctness, correctness_sha256 = _passed_release_tests(root, settings.correctness, "slow")

    def verify() -> None:
        record.verify(root)
        if verify_correctness is not None:
            verify_correctness()

    reporter = ProgressReporter() if progress is None else progress
    measure_and_retain(
        root,
        settings.measurement,
        record.pair,
        payload=settings.payload,
        manifest=settings.manifest,
        working_tree=record.working_tree,
        allow_git_mutations=allow_git_mutations,
        verify=verify,
        checkpoint=checkpoint,
        correctness_sha256=correctness_sha256,
        resume=resume,
        progress=reporter,
        read_release=_series_reader(settings.repository) if isinstance(record.pair, (SeriesPair, SeriesBaseline)) else None,
    )
    if before_promotion is not None:
        before_promotion()
    with reporter.stage("publication"):
        if owner is not None:
            from research_repo_tools.candidate_handoff import capture_candidate_handoff

            plan, _, _ = capture_candidate_handoff(root, settings, owner)
        else:
            plan = _release_report_plan(root, settings)
        return publish_publication(plan)


def _series_reader(repository: str) -> Callable[[str], object]:
    from research_repo_tools.release_validation import api

    return partial(api, repository=repository)
