"""Public CLI composition for complete configured performance workflows."""

import argparse
import os
import tempfile
from pathlib import Path
from typing import assert_never

from research_repo_tools._diagnostics import nonempty_argument
lazy from research_repo_tools import criterion, evidence, release_assets
lazy from research_repo_tools.config import Config
lazy from research_repo_tools.files import _validate_distinct_paths
lazy from research_repo_tools.measurement import MeasurementConfig, load_measurement, measure_checkout, resolve_revision
lazy from research_repo_tools.performance_reports import render_report
lazy from research_repo_tools.publication import _inventory, _path
lazy from research_repo_tools.release_pairs import ExplicitPair, parse_pair_selection, resolve_pair
lazy from research_repo_tools.releases import published_releases

COMMANDS = {
    "assets",
    "baseline",
    "capture",
    "convert",
    "export",
    "first-release",
    "measure",
    "prepare",
    "promote",
    "readme",
    "release",
    "release-draft",
    "release-upload",
}


def add_command(commands, name: str) -> None:
    """Register arguments for the requested performance workflow."""
    help_text = {
        "assets": "compare authenticated published release assets without measuring",
        "baseline": "measure a checked-out tag and package a shared release baseline",
        "capture": "freeze local candidate assertions and publisher receipt before report promotion",
        "convert": "convert verified historical CSV into new shared evidence paths",
        "export": "export verified comparison evidence as CSV",
        "first-release": "retain and promote one complete acquisition before the first stable release",
        "measure": "measure configured benchmarks in read-only exports or authorized worktrees",
        "prepare": "save independent release assertions under ignored scratch storage",
        "promote": "promote/archive new evidence or rerender the retained current report offline",
        "readme": "publish README from retained evidence and independent prepared or explicit assertions",
        "release": "measure a prepared pair and retain/promote its report; publish README separately",
        "release-draft": "require an existing mutable stable GitHub draft release",
        "release-upload": "attach verified inert bytes, reuse identical retries, and optionally publish",
    }
    command = commands.add_parser(name, help=help_text[name])
    if name in {"baseline", "capture", "convert", "first-release", "measure", "prepare", "promote", "readme", "release"}:
        command.add_argument("configuration")
    if name == "capture":
        command.add_argument("--hosted", action="store_true", help="record the original GitHub Actions producer from its environment")
        command.add_argument("--owner", help="trusted owner directory outside the source checkout")
        command.add_argument("--promote", action="store_true", help="promote the exact planned report after retaining the owner record")
    if name == "first-release":
        command.add_argument("--manifest", required=True, help="original evidence envelope in root-relative scratch storage")
        command.add_argument("--owner", required=True, help="trusted owner directory outside the source checkout")
        command.add_argument("--payload", required=True, help="original run payload in root-relative scratch storage")
        command.add_argument("--report", required=True, help="root-relative schema-2 complete-run report declaration")
        command.add_argument("--repository", required=True, help="GitHub repository whose stable release history must be empty")
        command.add_argument("--retained", action="store_true", help="retry capture and promotion from the original scratch pair without measurement")
    if name in {"prepare", "release"}:
        command.add_argument("--allow-git-mutations", action="store_true", help="authorize only requested tag fetching or configured temporary worktrees")
    if name in {"capture", "measure", "prepare", "release"}:
        command.add_argument("--release-intent", action="store_true", help="require published upstream tooling before acquisition effects")
    if name in {"first-release", "measure", "release"}:
        command.add_argument("--checkpoint", help="ignored root-relative checkpoint directory for suite measurements")
        command.add_argument("--progress", choices=("human", "json", "none"), default="human", help="advisory status on stderr")
        command.add_argument("--progress-cadence", type=float, default=300.0, help="heartbeat interval in seconds (default: 300, at least 1)")
        command.add_argument("--resume", action="store_true", help="validate and reuse completed units from --checkpoint")
    if name in {"prepare", "release"}:
        command.add_argument("--owner", help="new external owner directory for the original candidate handoff")
    if name == "prepare":
        command.add_argument("--checkpoint", help="checkpoint selected for the subsequent acquisition")
        command.add_argument("--fetch-tags", action="store_true", help="fetch repository tags before selection; also requires --allow-git-mutations")
    if name == "readme":
        from research_repo_tools.performance import _add_crate_archive

        _add_crate_archive(command)
        for phase in ("baseline", "current"):
            command.add_argument(f"--{phase}-release")
            command.add_argument(f"--{phase}-revision")
        mode = command.add_mutually_exclusive_group()
        mode.add_argument("--check", action="store_true")
        mode.add_argument("--preview", action="store_true")
    if name in {"assets", "measure"}:
        command.add_argument("current", nargs="?", type=nonempty_argument)
        command.add_argument("baseline", nargs="?", type=nonempty_argument)
        command.add_argument("--order", choices=("published", "version"), default="published")
        command.add_argument("--repository", required=name == "assets")
    if name == "assets":
        command.add_argument("--asset-template", required=True, help="exact filename with one {tag} placeholder")
        command.add_argument("--legacy-configuration", type=nonempty_argument, help="explicit historical archive metadata layout")
    if name == "measure":
        command.add_argument("--allow-git-mutations", action="store_true", help="permit temporary worktree creation/removal for measurement")
        command.add_argument("--backend", choices=("export", "worktree"), help="source isolation backend; must agree with complete declaration")
        command.add_argument("--mode", choices=("current-vs-latest", "explicit", "infer-release"))
    if name in {"assets", "convert", "measure"}:
        command.add_argument("--payload", required=True)
        command.add_argument("--manifest", required=True)
        command.add_argument("--report", type=nonempty_argument)
    if name == "baseline":
        command.add_argument("tag")
        command.add_argument("output")
    if name in {"export", "convert"}:
        command.add_argument("source_payload")
        command.add_argument("source_manifest")
    if name == "export":
        command.add_argument("output")
    if name == "promote":
        command.add_argument(
            "--from-release", action="store_true", help="use the report, raw evidence and protected correctness inputs from a release declaration"
        )
        command.add_argument("--payload")
        command.add_argument("--manifest")
        mode = command.add_mutually_exclusive_group()
        mode.add_argument("--check", action="store_true")
        mode.add_argument("--preview", action="store_true")
    if name in {"release-draft", "release-upload"}:
        command.add_argument("repository")
        command.add_argument("tag")
    if name == "release-upload":
        command.description = (
            "Without --target, capture the current remote tag commit for this invocation. "
            "This cannot detect tag movement before invocation or bind an earlier build. "
            "To bind an expected commit, run release-draft --commit before the build "
            "and pass its trusted JSON output with --target."
        )
        command.add_argument("asset")
        command.add_argument("--publish", action="store_true", help="publish only after attachment verification and a fresh mutable-draft check")
        command.add_argument("--target", help="trusted JSON target captured by release-draft --commit; repository/tag must match")
    if name == "release-draft":
        command.add_argument("--commit", help="expected full tag commit; enables verified target output")
        command.add_argument("--expected-title", help="assert an exact release title, for example the tag")
        command.add_argument("--output", help="write target JSON here; otherwise print JSON when --commit is supplied")


def _outputs(args: argparse.Namespace, settings: Config, retained: evidence.Evidence, *, inputs: tuple[str, ...] = ()) -> None:
    root = settings.root
    payload, manifest = _path(root, args.payload), _path(root, args.manifest)
    reports = {}
    if args.report is not None:
        from research_repo_tools.complete_runs import RUN_SCHEMAS, render_run

        reports[_path(root, args.report)] = (
            render_run(retained, report_path=args.report, payload_path=args.payload, manifest_path=args.manifest)
            if retained.payload_schema in RUN_SCHEMAS
            else render_report(retained)
        )
    targets = (payload, manifest, *reports)
    _validate_distinct_paths((*targets, *(_path(root, name) for name in inputs)))
    evidence.publish_evidence(retained, payload, manifest, reports=reports, immutable=targets if args.action == "convert" else ())


def _asset_pair(args: argparse.Namespace, settings: Config) -> evidence.Evidence:
    if (args.current is None) != (args.baseline is None):
        raise ValueError("current and baseline tags must be provided together")
    releases = () if args.current is not None else published_releases(settings.root, repository=args.repository)
    pair = resolve_pair(
        ExplicitPair(args.current, args.baseline) if args.current is not None else "published-latest",
        releases=releases,
        order=args.order,
    )
    if args.asset_template.count("{tag}") != 1 or "{" in args.asset_template.replace("{tag}", "") or "}" in args.asset_template.replace("{tag}", ""):
        raise ValueError("asset template requires exactly one {tag} placeholder and no other braces")
    samples = {}
    sources = {}
    legacy = _path(settings.root, args.legacy_configuration).read_bytes() if args.legacy_configuration else None
    with tempfile.TemporaryDirectory(prefix="research-release-comparison-") as temporary:
        for side, tag in (("baseline", pair.baseline), ("current", pair.current)):
            archive = Path(temporary) / f"{side}.tar.gz"
            release_assets.download_release_asset(settings.root, args.repository, tag, args.asset_template.replace("{tag}", tag), archive)
            samples[side], sources[side] = release_assets.read_baseline(archive, legacy_configuration=legacy, expected_tag=tag)
            if dict(sources[side].context).get("release") != tag:
                raise ValueError(f"{side} asset provenance does not identify the requested release")
    comparison = criterion.compare_samples(samples["baseline"], samples["current"])
    if not comparison.comparisons:
        raise ValueError("release assets have no common benchmark rows")
    return evidence.Evidence(criterion.serialize_comparison(comparison), criterion.COMPARISON_SCHEMA, tuple(sources.items()))


def run(args: argparse.Namespace, settings: Config) -> int:
    """Execute the selected acquisition, reporting, or release-publication workflow."""
    root = settings.root
    if getattr(args, "release_intent", False) and args.action not in {"prepare", "release"}:
        from research_repo_tools.dependency_provenance import check_release_dependencies

        check_release_dependencies(root, packages=settings.release.published_dependencies)
    if args.action == "first-release":
        _first_release(args, settings)
        return 0
    if args.action in {"capture", "prepare", "readme", "release"}:
        from research_repo_tools.performance import _crate_archives, _phase_identities, _write_stdout
        from research_repo_tools.performance_release import load_performance_release, load_readme_plan, measure_release, prepare_performance
        from research_repo_tools.publication import preview_publication, publish_publication

        if args.action == "capture":
            from research_repo_tools.candidate_handoff import capture_candidate_handoff
            from research_repo_tools.candidate_hosted import _actions_producer
            from research_repo_tools.evidence import deterministic_json
            from research_repo_tools.performance_release import _acquisition_owner

            workflow = load_performance_release(root, args.configuration)
            if args.owner is None and not args.release_intent:
                raise ValueError("capture requires --release-intent or an explicit --owner")
            owner = settings.path(args.owner) if args.owner is not None else _acquisition_owner(root, workflow, None)
            plan, acquisition, publication = capture_candidate_handoff(root, workflow, owner, producer=_actions_producer(os.environ) if args.hosted else None)
            if args.promote:
                publish_publication(plan)
            _write_stdout(deterministic_json({"owner_directory": str(owner.resolve()), "acquisition_sha256": acquisition, "publication_sha256": publication}))
        elif args.action == "prepare":
            record = prepare_performance(
                root,
                args.configuration,
                fetch_tags=args.fetch_tags,
                allow_git_mutations=args.allow_git_mutations,
                release_intent=args.release_intent,
                dependencies=settings.release.published_dependencies,
                owner=settings.path(args.owner) if args.owner is not None else None,
                checkpoint=args.checkpoint,
            )
            workflow = load_performance_release(root, args.configuration)
            phases = "".join(f"{phase.title()}: {tag} {revision}\n" for phase, (tag, revision) in record.identities.items())
            _write_stdout(f"{phases}Saved preparation: {workflow.preparation}\n".encode("utf-8"))
        elif args.action == "release":
            measure_release(
                root,
                args.configuration,
                release_intent=args.release_intent,
                allow_git_mutations=args.allow_git_mutations,
                checkpoint=args.checkpoint,
                resume=args.resume,
                progress=_progress(args),
                dependencies=settings.release.published_dependencies,
                owner=settings.path(args.owner) if args.owner is not None else None,
            )
            print("Retained measurement and report. README publication is a separate step.")
        else:
            workflow = load_performance_release(root, args.configuration)
            plan = load_readme_plan(root, workflow, identities=_phase_identities(args) or None, crate_archives=_crate_archives(args))
            if args.preview:
                _write_stdout(preview_publication(plan).encode("utf-8"))
            elif args.check:
                return int(bool(plan.changed_paths))
            else:
                publish_publication(plan)
                print("README publication is current.")
        return 0
    if args.action == "release-draft":
        if args.output is not None and not args.output.strip():
            raise ValueError("--output must be a nonempty path")
        if args.commit is not None:
            from research_repo_tools.performance import _write_stdout

            target = release_assets.preflight_release_target(root, args.repository, args.tag, args.commit, expected_title=args.expected_title)
            payload = release_assets.serialize_release_target(target)
            if args.output is not None:
                from research_repo_tools.files import replace_many

                replace_many({settings.path(args.output): payload})
            else:
                _write_stdout(payload)
        else:
            if args.output is not None or args.expected_title is not None:
                raise ValueError("release target output/title assertions require --commit")
            release_assets.require_draft(release_assets.lookup_release(root, args.repository, args.tag))
    elif args.action == "release-upload":
        if args.target is not None and not args.target.strip():
            raise ValueError("--target must be a nonempty path")
        target = release_assets._read_target(settings.path(args.target)) if args.target is not None else None
        release_assets.publish_release_asset(root, args.repository, args.tag, settings.path(args.asset), target=target, publish=args.publish)
    elif args.action == "baseline":
        from research_repo_tools.release_discovery import normalize_tag

        tag = normalize_tag(args.tag)
        if resolve_revision(root, "HEAD") != resolve_revision(root, tag):
            raise ValueError("baseline packaging requires HEAD at the selected existing tag")
        config = load_measurement(root, args.configuration)
        if not isinstance(config, MeasurementConfig):
            raise ValueError("baseline assets require schema-1 measurement; retain complete runs through measure/promote")
        from research_repo_tools.process import run_git_bytes
        from research_repo_tools.publication import verify_tagged_files

        # HEAD alone does not prove that a tagged checkout's files are clean.
        run_git_bytes(["--no-pager", "diff", "--quiet", "HEAD", "--"], cwd=root)
        inputs = tuple(sorted(set(_inventory(root, config.sources) + _inventory(root, config.harness))))
        verify_tagged_files(root, tag, {name: _path(root, name).read_bytes() for name in inputs}, revision=resolve_revision(root, "HEAD"))
        protected = tuple(dict.fromkeys((args.configuration, *inputs)))
        _validate_distinct_paths(tuple(_path(root, name) for name in (args.output, *protected)))
        sample, source = measure_checkout(root, config, tag, mode="tag")
        release_assets.package_baseline(sample, source, _path(root, args.output))
    elif args.action == "measure":
        if (args.current is None) != (args.baseline is None):
            raise ValueError("current and baseline tags must be provided together")
        from research_repo_tools.benchmark_series import SeriesBaseline, SeriesPair
        from research_repo_tools.performance_acquisition import measure_and_retain
        from research_repo_tools.performance_release import select_measurement_pair

        pair, working_tree = select_measurement_pair(
            root,
            args.configuration,
            repository=args.repository,
            selection=parse_pair_selection(
                args.mode or ("explicit" if args.current is not None else "infer-release"), current=args.current, baseline=args.baseline
            ),
            order=args.order,
        )
        if isinstance(pair, (SeriesBaseline, SeriesPair)):
            raise ValueError("declared series acquisition requires performance prepare and performance release --owner")
        measure_and_retain(
            root,
            args.configuration,
            pair,
            payload=args.payload,
            manifest=args.manifest,
            report=args.report,
            working_tree=working_tree,
            allow_git_mutations=args.allow_git_mutations,
            backend=args.backend,
            checkpoint=args.checkpoint,
            resume=args.resume,
            progress=_progress(args),
        )
    elif args.action == "assets":
        _outputs(args, settings, _asset_pair(args, settings), inputs=(args.legacy_configuration,) if args.legacy_configuration else ())
    elif args.action == "convert":
        from research_repo_tools.legacy_evidence import convert_csv

        retained = convert_csv(
            _path(root, args.source_payload).read_bytes(), _path(root, args.source_manifest).read_bytes(), _path(root, args.configuration).read_bytes()
        )
        _outputs(args, settings, retained, inputs=(args.configuration, args.source_payload, args.source_manifest))
    elif args.action == "export":
        from research_repo_tools.files import replace_many

        paths = tuple(_path(root, name) for name in (args.source_payload, args.source_manifest, args.output))
        _validate_distinct_paths(paths)
        retained = evidence.load_evidence(paths[0], paths[1])
        if retained.payload_schema != criterion.COMPARISON_SCHEMA:
            raise ValueError("CSV export requires shared comparison evidence")
        replace_many({paths[2]: criterion.serialize_comparison_csv(criterion.parse_comparison(retained.payload))})
    elif args.action == "promote":
        from research_repo_tools.performance import _write_stdout
        from research_repo_tools.performance_reports import load_report_plan
        from research_repo_tools.publication import preview_publication, publish_publication

        if args.from_release:
            from research_repo_tools.performance_release import _release_report_plan, load_performance_release

            if args.payload is not None or args.manifest is not None:
                raise ValueError("--from-release uses the declared payload and manifest; omit --payload and --manifest")
            plan = _release_report_plan(root, load_performance_release(root, args.configuration))
        elif args.check and args.payload is None and args.manifest is None:
            from research_repo_tools.report_inventory import StaleReport, check_report

            checked = check_report(root, args.configuration)
            match checked:
                case StaleReport():
                    print("Report inventory: stale.")
                    return 1
                case "current" | "uninitialized":
                    print(f"Report inventory: {checked}.")
                    return 0
                case _:
                    assert_never(checked)
        else:
            plan = load_report_plan(root, args.configuration, payload=args.payload, manifest=args.manifest)
        if args.preview:
            _write_stdout(preview_publication(plan).encode("utf-8"))
        elif args.check:
            return int(bool(plan.changed_paths))
        else:
            for path in publish_publication(plan):
                print(f"Updated {path.relative_to(root).as_posix()}")
    return 0


def _first_release(args: argparse.Namespace, settings: Config) -> None:
    """Acquire or reuse the first release's measurements and publish the report after capturing its handoff records."""
    from functools import partial

    from research_repo_tools.candidate_handoff import capture_first_release_handoff
    from research_repo_tools.dependency_provenance import check_release_dependencies
    from research_repo_tools.evidence import deterministic_json
    from research_repo_tools.files import _directory_target
    from research_repo_tools.performance import _write_stdout
    from research_repo_tools.performance_acquisition import measure_and_retain
    from research_repo_tools.publication import publish_publication
    from research_repo_tools.release_assets import _repository
    from research_repo_tools.release_discovery import require_first_release_history
    from research_repo_tools.release_metadata import read_package_info
    from research_repo_tools.release_pairs import FirstRelease
    from research_repo_tools.release_validation import api
    from research_repo_tools.report_inventory import report_configuration
    from research_repo_tools.suite_measurement import SuiteMeasurementPlan

    root = settings.root
    repository = _repository(args.repository)
    selection = FirstRelease("v" + read_package_info(root).version)
    owner = settings.path(args.owner).absolute()
    target = _directory_target(owner)
    _validate_distinct_paths((root, target))
    paths = tuple(_path(root, name) for name in (args.configuration, args.report, args.payload, args.manifest))
    _validate_distinct_paths(paths)
    if args.retained and (args.resume or args.checkpoint is not None):
        raise ValueError("retained promotion does not use acquisition checkpoints")
    read = partial(api, repository=repository)
    require_first_release_history(read)
    if not args.retained:
        if target.exists() or any(path.exists() for path in paths[2:]):
            raise ValueError("original owner or scratch evidence already exists; recover it with --retained")
        _, report = report_configuration(root, args.report)
        if type(report["schema"]) is not int or report["schema"] != 2:
            raise ValueError("first-release acquisition requires a schema-2 complete-run report")
        measurement = load_measurement(root, args.configuration)
        if not isinstance(measurement, SuiteMeasurementPlan) or measurement.schedule is not None:
            raise ValueError("first-release acquisition requires an unscheduled suite measurement")
        for suite in measurement.suites:
            context = dict(suite.measurement.measurement.context)
            if (context.get("repository"), context.get("acquisition-owner")) != (repository, "local"):
                raise ValueError("first-release suite must declare its repository and local acquisition owner")
        if not any(series.phase == "current" for suite in measurement.suites for series in suite.measurement.series):
            raise ValueError("first-release acquisition requires at least one current-phase series")
        check_release_dependencies(root, packages=settings.release.published_dependencies)
        measure_and_retain(
            root,
            args.configuration,
            selection,
            payload=args.payload,
            manifest=args.manifest,
            working_tree=True,
            checkpoint=args.checkpoint,
            resume=args.resume,
            progress=_progress(args),
            read_release=read,
        )
    plan, acquisition, publication = capture_first_release_handoff(
        root,
        owner,
        selection,
        repository=repository,
        measurement=args.configuration,
        report=args.report,
        payload=args.payload,
        manifest=args.manifest,
        read_release=read,
    )
    require_first_release_history(read)
    publish_publication(plan)
    _write_stdout(deterministic_json({"owner_directory": str(target), "acquisition_sha256": acquisition, "publication_sha256": publication}))


def _progress(args: argparse.Namespace):
    from research_repo_tools.performance_progress import ProgressReporter

    return ProgressReporter(mode=args.progress, cadence=args.progress_cadence)
