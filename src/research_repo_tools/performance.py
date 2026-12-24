"""Composable CLI operations for comparison data and retained evidence."""

import argparse
from os.path import commonpath
from pathlib import Path

from research_repo_tools._console import write_json_stdout
from research_repo_tools._console import write_stdout as _write_stdout
from research_repo_tools._diagnostics import nonempty_argument
lazy from research_repo_tools import archives, criterion, evidence
lazy from research_repo_tools.config import Config
lazy from research_repo_tools.files import _paths_alias, _publish_new_file, replace_many


def _run_report_paths(settings: Config, payload: str, manifest: str, output: str | None) -> dict[str, str]:
    from research_repo_tools.publication import _publication_name

    if output is None:
        return {}
    paths = [settings.path(name).resolve() for name in (output, payload, manifest)]
    try:
        root = Path(commonpath([path.parent for path in paths]))
        names = [_publication_name(path.relative_to(root).as_posix()) for path in paths]
    except ValueError:
        # Existing CLI paths may span Windows drives or use names outside the
        # portable publication contract. Keep those outputs explicitly unlinked.
        return {}
    return dict(zip(("report_path", "payload_path", "manifest_path"), names, strict=True))


def _phase_identities(args: argparse.Namespace) -> dict[str, tuple[str, str]]:
    """Collect explicit release/revision pairs from publication or README arguments."""
    identities: dict[str, tuple[str, str]] = {}
    for phase in ("baseline", "current"):
        release, revision = getattr(args, f"{phase}_release"), getattr(args, f"{phase}_revision")
        if (release is None) != (revision is None):
            raise ValueError(f"--{phase}-release and --{phase}-revision must be supplied together")
        if release is not None:
            identities[phase] = (release, revision)
    return identities


def _add_crate_archive(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--crate-archive",
        nargs=2,
        action="append",
        metavar=("SERIES", "PATH"),
        help="verify a dependency series against a root-relative .crate file (repeatable)",
    )


def _crate_archives(args: argparse.Namespace) -> dict[str, str]:
    pairs = args.crate_archive or []
    archives = dict[str, str](pairs)
    if len(archives) != len(pairs):
        raise ValueError("duplicate crate archive for a series")
    return archives


def add_commands(groups) -> None:
    """Register the shared benchmark acquisition, comparison, and evidence commands."""
    from research_repo_tools.performance_workflows import add_command

    commands = groups.add_parser("performance", help="compare timings and verify retained evidence").add_subparsers(dest="action", required=True)
    assemble = commands.add_parser("assemble-suites", help="verify and archive the complete union of independent Criterion suites")
    assemble.add_argument("configuration")
    assemble.add_argument("archives", nargs="+")
    assemble.add_argument("--output", required=True)
    assemble.add_argument("--revision", required=True)
    assemble.add_argument("--session", required=True, help="independent collection attempt identity shared by all suite jobs")
    assemble.add_argument("--saved-sample")
    add_command(commands, "assets")
    add_command(commands, "baseline")
    calibration = commands.add_parser("calibrate", help="collect a Criterion calibration session or series, or report retained evidence")
    calibration.add_argument("configuration")
    calibration.add_argument("--checkpoint", required=True)
    mode = calibration.add_mutually_exclusive_group(required=True)
    mode.add_argument("--report", action="store_true", help="regenerate the JSON report from retained sessions")
    mode.add_argument("--series", action="store_true", help="collect remaining references and admitted trials and emit the final report")
    mode.add_argument("--session", help="predeclared reference-N or trial-N session")
    calibration.add_argument("--resume", action="store_true", help="continue an existing calibration checkpoint")
    add_command(commands, "capture")
    commands.add_parser("cargo-fingerprint", help="print versioned Cargo build provenance for this measurement checkout")
    command_timing = commands.add_parser("command-time", help="acquire exploratory external-command wall timings, separate from Criterion")
    command_timing.add_argument("configuration")
    command_timing.add_argument("--output", required=True, help="absent root-relative JSON report path; existing reports are preserved")
    compare = commands.add_parser("compare", help="write deterministic comparison JSON from two Criterion sample trees")
    compare.add_argument("baseline", type=nonempty_argument)
    compare.add_argument("current", type=nonempty_argument)
    compare.add_argument("--baseline-sample", default="new")
    compare.add_argument("--current-sample", default="new")
    compare.add_argument("--output")
    compare.add_argument("--format", choices=("csv", "json", "markdown"), default="json")
    compare.add_argument("--statistic", choices=("mean", "median"), default="median")
    compare.add_argument("--unit", choices=("ms", "ns", "s", "us"), default="ns")
    add_command(commands, "convert")
    discover = commands.add_parser("discover", help="run configured native list commands and retain semantic Criterion IDs")
    discover.add_argument("configuration")
    discover.add_argument("--output", required=True)
    add_command(commands, "export")
    extract = commands.add_parser("extract", help="safely extract a tar/ZIP asset into an absent directory")
    extract.add_argument("archive")
    extract.add_argument("destination")
    extract.add_argument("--sha256")
    fetch = commands.add_parser("fetch", help="download an HTTPS asset and verify its required digest")
    fetch.add_argument("url")
    fetch.add_argument("destination")
    fetch.add_argument("--sha256", required=True)
    add_command(commands, "first-release")
    host = commands.add_parser("host", help="capture versioned host observations without compatibility policy")
    host.add_argument("--output", required=True)
    add_command(commands, "measure")
    pack = commands.add_parser("pack-suite", help="verify and archive one Criterion suite with its original runner provenance")
    pack.add_argument("configuration")
    pack.add_argument("suite")
    pack.add_argument("--output", required=True)
    pack.add_argument("--revision", required=True)
    pack.add_argument("--session", required=True)
    pack.add_argument("--host", required=True, help="host JSON captured on the measurement runner")
    pack.add_argument("--started-at", required=True, type=int, help="measurement start in UTC Unix seconds")
    pack.add_argument("--finished-at", required=True, type=int, help="measurement end in UTC Unix seconds")
    pack.add_argument("--context", action="append", default=[], metavar="KEY=VALUE", help="retain command, features or other measurement context")
    pack.add_argument("--source-sha256")
    pack.add_argument("--harness-sha256")
    pack.add_argument("--criterion-dir")
    pack.add_argument("--saved-sample")
    add_command(commands, "prepare")
    profile = commands.add_parser("profile", help="capture configured profiling context and native Rust/Cargo declarations")
    profile.add_argument("configuration")
    profile.add_argument("--output", required=True)
    add_command(commands, "promote")
    publish = commands.add_parser("publish", help="publish a marked document section and figures from verified retained evidence")
    publish.add_argument("configuration", help="publication TOML path relative to the consumer root")
    publish.add_argument("--artifacts-only", action="store_true", help="render only configured figures and CSV without editing a document")
    _add_crate_archive(publish)
    for phase in ("baseline", "current"):
        publish.add_argument(f"--{phase}-release", help=f"independent {phase} release assertion")
        publish.add_argument(f"--{phase}-revision", help=f"independent full {phase} commit assertion")
    mode = publish.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="validate and return 1 when outputs differ; write nothing")
    mode.add_argument("--preview", action="store_true", help="validate and print candidate diffs; write nothing")
    add_command(commands, "readme")
    add_command(commands, "release")
    add_command(commands, "release-draft")
    add_command(commands, "release-upload")
    render = commands.add_parser("render", help="render verified retained comparison data without measuring")
    render.add_argument("payload")
    render.add_argument("manifest")
    render.add_argument("--output")
    verify = commands.add_parser("verify", help="verify an evidence envelope and its exact payload digest")
    verify.add_argument("payload")
    verify.add_argument("manifest")
    verify.add_argument("--measurement", type=nonempty_argument, help="independent common measurement policy for complete-run eligibility")
    saved = commands.add_parser("verify-saved", help="validate complete fresh and saved Criterion samples and exact raw bytes")
    saved.add_argument("configuration")
    saved.add_argument("--criterion-dir", help="root-relative Criterion output directory (for example the release CRITERION_HOME)")
    saved.add_argument("--saved-sample", help="actual safe saved sample name for this release")
    saved.add_argument("--suite", help="verify one included suite after validating the entire retained inventory and configuration")


def run(args: argparse.Namespace, settings: Config) -> int:
    """Dispatch a performance command using the consumer configuration and return its exit status."""
    from research_repo_tools import performance_workflows

    if args.action == "cargo-fingerprint":
        from research_repo_tools.cargo_fingerprint import cargo_fingerprint

        write_json_stdout(cargo_fingerprint(settings.root), sort_keys=True)
        return 0
    if args.action == "calibrate":
        from research_repo_tools.calibration import calibrate

        _write_stdout(calibrate(settings.root, args.configuration, args.checkpoint, session=args.session, resume=args.resume, series=args.series))
        return 0
    if args.action in performance_workflows.COMMANDS:
        return performance_workflows.run(args, settings)
    if args.action in {"assemble-suites", "pack-suite"}:
        from research_repo_tools.criterion_suites import SuiteRun, assemble_saved_suites, pack_saved_suite
        from research_repo_tools.host_metadata import parse_host
        from research_repo_tools.publication import _path

        if args.action == "assemble-suites":
            result = assemble_saved_suites(
                settings.root,
                args.configuration,
                tuple(args.archives),
                args.output,
                revision=args.revision,
                session=args.session,
                saved_sample=args.saved_sample,
            )
        else:
            if any("=" not in value for value in args.context):
                raise ValueError("suite context requires KEY=VALUE entries")
            provenance = evidence.Provenance(
                args.revision, args.source_sha256, args.harness_sha256, tuple((value.partition("=")[0], value.partition("=")[2]) for value in args.context)
            )
            run = SuiteRun(provenance, args.session, parse_host(_path(settings.root, args.host).read_bytes()), args.started_at, args.finished_at)
            result = pack_saved_suite(
                settings.root, args.configuration, args.suite, args.output, run=run, saved_sample=args.saved_sample, criterion_dir=args.criterion_dir
            )
        print(f"Archived {len(result.cases)} verified Criterion benchmarks")
        return 0
    if args.action == "command-time":
        from research_repo_tools.command_timing import publish_command_timing, summarize_commands

        _write_stdout(summarize_commands(publish_command_timing(settings.root, args.configuration, args.output)).encode("utf-8"))
        return 0
    if args.action == "discover":
        from research_repo_tools.criterion_inventory import discover_inventory, load_discovery, serialize_inventory
        from research_repo_tools.publication import _path

        output = _path(settings.root, args.output)
        if _paths_alias(output, _path(settings.root, args.configuration)):
            raise ValueError("inventory output must be distinct from configuration")
        if output.exists():
            raise ValueError("inventory output already exists; select a new path to preserve evidence")
        inventory = discover_inventory(settings.root, load_discovery(settings.root, args.configuration))
        _publish_new_file(output, serialize_inventory(inventory))
    elif args.action == "verify-saved":
        from research_repo_tools.criterion_baselines import load_saved_sample, validate_saved_sample
        from research_repo_tools.criterion_inventory import _directory

        plan = load_saved_sample(settings.root, args.configuration, saved_sample=args.saved_sample, criterion_dir=args.criterion_dir, suite=args.suite)
        result = validate_saved_sample(
            _directory(settings.root, plan.criterion_dir),
            plan.saved_sample,
            plan.policy,
            fresh_sample=plan.fresh_sample,
            raw_files=plan.raw_files,
            storage_paths=plan.storage_paths,
        )
        print(f"Verified {len(result.cases)} complete saved Criterion benchmarks")
    elif args.action in {"host", "profile"}:
        from research_repo_tools.files import _validate_distinct_paths
        from research_repo_tools.host_metadata import capture_host, capture_profile, serialize_host
        from research_repo_tools.publication import _path

        output = _path(settings.root, args.output)
        if args.action == "profile":
            import tomllib

            raw = tomllib.loads(_path(settings.root, args.configuration).read_text(encoding="utf-8"))
            protected = [args.configuration, *(raw[key] for key in ("rust-toolchain", "cargo-manifest") if isinstance(raw.get(key), str))]
            if isinstance(raw.get("measurement"), str):
                from research_repo_tools.measurement import MeasurementConfig, load_measurement
                from research_repo_tools.publication import _inventory
                from research_repo_tools.suite_measurement import SuiteMeasurementPlan

                selected = load_measurement(settings.root, raw["measurement"])
                protected.extend((raw["measurement"], *_inventory(settings.root, selected.sources), *_inventory(settings.root, selected.harness)))
                # The suite controller inherits only the first suite's dependencies.
                plans = (suite.measurement for suite in selected.suites) if isinstance(selected, SuiteMeasurementPlan) else (selected,)
                for plan in plans:
                    config = plan if isinstance(plan, MeasurementConfig) else plan.measurement
                    protected.extend(path for _, path in (*config.dependencies, *config.dependency_records))
            protected = list(dict.fromkeys(protected))
            _validate_distinct_paths((output, *(_path(settings.root, name) for name in protected)))
            data = capture_profile(settings.root, args.configuration)
        else:
            data = serialize_host(capture_host(settings.root))
        replace_many({output: data})
    elif args.action == "publish":
        from research_repo_tools.publication import preview_publication, publish_publication
        from research_repo_tools.publication_config import load_publication

        plan = load_publication(
            settings.root, args.configuration, identities=_phase_identities(args), artifacts_only=args.artifacts_only, crate_archives=_crate_archives(args)
        )
        if args.preview:
            _write_stdout(preview_publication(plan).encode("utf-8"))
        elif args.check:
            for path in plan.changed_paths:
                print(f"Stale publication: {path.relative_to(plan.root).as_posix()}")
            return int(bool(plan.changed_paths))
        else:
            changed = publish_publication(plan)
            for path in changed:
                print(f"Updated {path.relative_to(plan.root).as_posix()}")
            if not changed:
                print("Publication is already current.")
    elif args.action == "extract":
        archives.extract_archive(settings.path(args.archive), settings.path(args.destination), expected_sha256=args.sha256)
    elif args.action == "fetch":
        archives.download_asset(args.url, settings.path(args.destination), expected_sha256=args.sha256)
    elif args.action == "verify":
        result = evidence.load_evidence(settings.path(args.payload), settings.path(args.manifest))
        if args.measurement is not None:
            from research_repo_tools.common_measurement import validate_run_policy
            from research_repo_tools.measurement import load_measurement

            validate_run_policy(result, load_measurement(settings.root, args.measurement))
        print(f"Verified envelope and payload SHA-256: {result.payload_schema}")
    else:
        if args.output == "":
            raise ValueError("--output must be a nonempty path")
        if args.action == "compare":
            roots = (settings.path(args.baseline), settings.path(args.current))
            baseline = criterion.collect_sample(roots[0], args.baseline_sample, statistic=args.statistic, unit=args.unit)
            current = criterion.collect_sample(roots[1], args.current_sample, statistic=args.statistic, unit=args.unit)
            comparison = criterion.compare_samples(baseline, current)
            if not comparison.comparisons:
                raise ValueError("no common Criterion benchmarks; inspect the selected sample directories")
            output = (
                criterion.render_comparison(comparison).encode("utf-8")
                if args.format == "markdown"
                else criterion.serialize_comparison_csv(comparison)
                if args.format == "csv"
                else criterion.serialize_comparison(comparison)
            )
            if args.output:
                destination = settings.path(args.output).resolve()
                if any(_paths_alias(ancestor, root) for root in roots for ancestor in (destination, *destination.parents)):
                    raise ValueError("comparison output must be outside both Criterion input roots")
        else:
            retained = evidence.load_evidence(settings.path(args.payload), settings.path(args.manifest))
            from research_repo_tools.complete_runs import RUN_SCHEMAS, render_run

            if retained.payload_schema not in {criterion.COMPARISON_SCHEMA, *RUN_SCHEMAS}:
                raise ValueError(f"render requires {criterion.COMPARISON_SCHEMA}; use the consumer adapter for {retained.payload_schema}")
            output = (
                render_run(retained, **_run_report_paths(settings, args.payload, args.manifest, args.output))
                if retained.payload_schema in RUN_SCHEMAS
                else criterion.render_comparison(criterion.parse_comparison(retained.payload)).encode("utf-8")
            )
            if args.output and any(_paths_alias(settings.path(args.output), settings.path(path)) for path in (args.payload, args.manifest)):
                raise ValueError("render output must be distinct from retained evidence inputs")
        if args.output:
            replace_many({settings.path(args.output): output})
        else:
            _write_stdout(output)
    return 0
