"""Common repository maintenance with standard defaults."""

import argparse
import os
import shlex
import stat
import sys
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import replace
from io import TextIOWrapper
from pathlib import Path
from typing import TypedDict

from research_repo_tools import __version__
from research_repo_tools._console import console_text, write_json_stdout
from research_repo_tools._console import write_stdout as _write_stdout
from research_repo_tools._diagnostics import CommandParser, nonempty_argument, workflow_diagnostic
from research_repo_tools.process import _COMMAND_ERRORS, format_exception_diagnostics
lazy import research_repo_tools.config as config
lazy from research_repo_tools.release_assets import ReleaseTarget


def _clean_mode(command: argparse.ArgumentParser, *, aggregate: bool = False) -> None:
    mode = command.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="remove the previewed artifacts; stop their writers first")
    mode.add_argument("--dry-run", action="store_true", help="preview only" if aggregate else "preview only (the default)")


def _export_option(command: argparse.ArgumentParser) -> None:
    command.add_argument("--file", type=Path, help="Append assignments to a file. Relative paths use --root. Defaults to GITHUB_ENV.")


def _export_file(args: argparse.Namespace, settings: config.Config) -> Path:
    """Resolve explicit files under the consumer root and runner paths from the invocation directory."""
    if args.file is not None:
        return settings.path(args.file)
    if destination := os.environ.get("GITHUB_ENV", ""):
        return Path(destination)
    raise ValueError(f"{args.group} export requires --file or GITHUB_ENV")


def _isolated_runtime_option(command: argparse.ArgumentParser) -> None:
    command.add_argument("--isolated-runtime", action="store_true", help="select managed tools outside the observed checkout (requires Python -I)")


def parser() -> argparse.ArgumentParser:
    """Build the shared CLI and its command-specific options."""
    result = CommandParser(description=__doc__)
    result.add_argument("--version", action="version", version=__version__)
    result.add_argument("--config", type=Path, help="TOML config; defaults to [tool.research-repo-tools] in pyproject.toml")
    result.add_argument("--root", type=Path, help="consumer root; defaults to the configuration directory")
    groups = result.add_subparsers(dest="group", required=True)
    actions = groups.add_parser("actions", help="check external allowlists/pin consistency and update selected commit pins").add_subparsers(
        dest="action", required=True
    )
    for name, help_text in {
        "allowlist": "check references against consumer selected-actions settings",
        "check": "check declared pin consistency offline without changing files",
        "update": "resolve and update explicitly selected commit pins",
    }.items():
        command = actions.add_parser(name, help=help_text, description=help_text)
        if name == "update":
            mode = command.add_mutually_exclusive_group()
            mode.add_argument("--apply-plan", metavar="ID", help="apply the reviewed candidate diff with this preview's plan ID")
            command.add_argument(
                "--candidate",
                action="append",
                default=[],
                metavar="ACTION@TAG[=SHA]",
                help="preview this exact release for a declared action or repository release group (repeatable)",
            )
            mode.add_argument("--check", action="store_true", help="preview and return nonzero when selected pins differ")
            mode.add_argument("--dry-run", action="store_true", help="preview resolved pins without writing")
        command.add_argument("--policy", type=Path, required=True, help="consumer selected-actions JSON or Actions update TOML")
        command.add_argument("paths", nargs="+", type=nonempty_argument, help="explicit workflow/composite action files or YAML directories")
    changelog = groups.add_parser("changelog", help="generate, normalize, archive, and extract release history").add_subparsers(dest="action", required=True)
    for name, help_text in {
        "archive": "rotate completed minor series from the existing changelog",
        "check": "validate the whole changelog and all archives without changing files",
        "generate": "generate and normalize history, then rotate completed minor series",
        "normalize": "normalize the existing changelog without regenerating history",
        "notes": "extract release notes from the root changelog or an archive",
        "rebuild": "preview the full changelog and archive diff or explicitly apply it",
        "tag": "create a local annotated tag from validated release notes",
    }.items():
        command = changelog.add_parser(name, help=help_text, description=help_text)
        if name in {"notes", "tag"}:
            command.add_argument("tag")
        if name in {"generate", "rebuild"}:
            command.add_argument("--tag")
            command.add_argument("--date")
        if name == "rebuild":
            command.add_argument("--apply", action="store_true", help="publish the validated rebuild")
        if name == "tag":
            command.add_argument("--acceptance", type=Path, metavar="PATH", help="require the reviewed candidate acceptance.json (relative to --root)")
            command.add_argument("--commit", help="require a clean checkout at this reviewed full commit SHA")
        if name in {"generate", "tag"}:
            command.add_argument("--dry-run", action="store_true", help="print candidate output without publishing")
        if name == "tag":
            command.add_argument("--force", action="store_true", help="replace an existing local tag")
            _isolated_runtime_option(command)
    ci = groups.add_parser("ci", help="export validated CI environment values").add_subparsers(dest="action", required=True)
    command = ci.add_parser("export", help="append checked single-line values to GITHUB_ENV")
    command.add_argument("names", nargs="+")
    _export_option(command)
    summary = "remove obsolete tools, retained coverage and stale finished reviews, then prune the shared uv cache across projects"
    clean = groups.add_parser("clean", help=summary, description=f"By default, {summary}. Stop writers first.", allow_abbrev=False)
    _clean_mode(clean, aggregate=True)
    clean.add_argument("--keep-root", type=Path, action="append", default=[], help="also retain this consumer's tool pins (repeatable)")
    coverage = groups.add_parser("coverage", help="clean retained data or summarize Cobertura coverage").add_subparsers(dest="action", required=True)
    _clean_mode(coverage.add_parser("clean", help="preview retained shards and runs; preserve current database and reports", allow_abbrev=False))
    from research_repo_tools.coverage import add_report_arguments

    add_report_arguments(coverage.add_parser("report"))
    deps = groups.add_parser("deps", help="maintain dependency and tool pins").add_subparsers(dest="action", required=True)
    uv = deps.add_parser("check-uv")
    uv.add_argument("--uv-executable", type=nonempty_argument)
    uv.add_argument("--output", help="validate captured output without running an executable")
    source = deps.add_parser("source", help="preview/apply a verified dependency-sources.toml selection")
    source.add_argument("name", help="configured source selection name")
    source.add_argument("--apply", action="store_true", help="apply the resolved manifest/lock candidate with recoverable multi-file publication")
    python_update = deps.add_parser("update-python")
    supplier = python_update.add_mutually_exclusive_group()
    supplier.add_argument("--adopt-supplier", metavar="SOURCE", help="adopt a newer compatible published RRT or promote its attested Git pin")
    python_update.add_argument("--all-projects", action="store_true", help="also upgrade locks and sync the main and declared independent Python projects")
    adoption_mode = python_update.add_mutually_exclusive_group()
    adoption_mode.add_argument("--apply-plan", metavar="ID", help="apply the reviewed --adopt-supplier plan")
    adoption_mode.add_argument("--dry-run", action="store_true", help="preview the named supplier transition and any declared workflow edits without writing")
    supplier.add_argument("--promote", metavar="SOURCE", help="promote a named exact Git source only if verified published artifacts contain the pin")
    python_update.add_argument("--promotion-prereleases", action="store_true", help="allow prereleases when selecting a verified promotion")
    python_update.add_argument("--promotion-versions", default="", help="PEP 440 version specifier restricting promotion candidates")
    tools = deps.add_parser("update-tools")
    tools.add_argument("--dry-run", action="store_true")
    deps.add_parser("update-uv", help="upgrade uv through its owner and reconcile its project pin").add_argument("--dry-run", action="store_true")
    archive = deps.add_parser("verify-artifact", help="verify one local wheel, sdist or .crate against the consumer lock and public registry")
    archive.add_argument("package")
    archive.add_argument("version")
    archive.add_argument("archive", help="archive path, relative to the consumer root or absolute")
    docs = groups.add_parser("docs", help="check Markdown source files").add_subparsers(dest="action", required=True)
    docs.add_parser("check-lines").add_argument("files", nargs="+")
    files = groups.add_parser("files", help="select tracked and nonignored inputs and batch commands").add_subparsers(dest="action", required=True)
    for action in ("check-lines", "list", "run"):
        command = files.add_parser(action)
        command.add_argument("--include", action="append", default=None if action == "check-lines" else [], help="Git pathspec; may be repeated")
        command.add_argument("--exclude", action="append", default=None if action == "check-lines" else [], help="POSIX glob; may be repeated")
        if action == "check-lines":
            command.add_argument("--limit", type=int, help="positive raw Unicode character limit; overrides text.line-limit")
        elif action == "list":
            command.add_argument("--null", action="store_true", help="separate file names with NUL")
        else:
            command.add_argument("--batch-size", type=int, default=100)
            command.add_argument("--timeout", type=float, default=300)
            command.add_argument("command", nargs=argparse.REMAINDER)
    notebooks = groups.add_parser("notebooks", help="inspect, review, validate, clean, execute, launch, reset, and synchronize notebooks").add_subparsers(
        dest="action", required=True
    )
    for action in ("advise", "check", "clear", "execute", "group", "inspect", "launch", "lint", "reset", "sync"):
        command = notebooks.add_parser(action)
        if action not in ("group", "launch", "sync"):
            command.add_argument("files", nargs="*" if action == "reset" else "+", help="literal paths relative to the consumer root")
        if action == "execute":
            command.add_argument("--cwd", type=nonempty_argument)
            command.add_argument("--output-dir", type=nonempty_argument)
            command.add_argument("--timeout", type=int, help="positive per-cell timeout in seconds")
        if action == "inspect":
            command.add_argument("--json", action="store_true", help="emit the versioned inspection schema")
            command.add_argument("--no-preview", action="store_true", help="omit source text previews")
        if action == "advise":
            command.add_argument("--strict", action="store_true", help="fail on advisory warnings as well as errors")
        if action == "launch":
            command.add_argument("notebook", nargs="?", help="literal .ipynb path relative to the consumer root; must be inside notebooks.cwd")
            command.add_argument("--browser", action=argparse.BooleanOptionalAction, default=None, help="open a browser (default: configured policy, false)")
            command.add_argument("--scratch-dir", help="consumer-relative directory for private Jupyter/IPython/Matplotlib state")
        if action == "lint":
            command.add_argument("--id-pattern", help="full-match regular expression for existing cell IDs; overrides configured policy")
        if action == "reset":
            command.add_argument(
                "--apply", action="store_true", help="explicitly restore source notebooks and delete declared scratch/checkpoints; default: preview"
            )
            command.add_argument("--revision", help="explicit Git revision to restore; default: index")
        if action in ("advise", "lint"):
            command.add_argument("--timeout", type=int, default=30, help="positive per-checker timeout in seconds (default: 30)")
    from research_repo_tools.performance import add_commands

    papers = groups.add_parser("papers", help="explicit reproducible dates, optional PDF checks and normalization").add_subparsers(dest="action", required=True)
    for action in ("check", "normalize", "source-date"):
        command = papers.add_parser(action)
        source = command.add_mutually_exclusive_group(required=True)
        source.add_argument("path", nargs="?", help="TeX source for source-date; PDF for check/normalize")
        source.add_argument("--paper", help="named consumer papers.documents declaration")
        if action != "source-date":
            command.add_argument("--min-pages", type=int)
            command.add_argument("--require-text", action="append")
            command.add_argument("--forbid-text", action="append")
            command.add_argument("--reference")
        if action == "normalize":
            command.add_argument("--tex")
            command.add_argument("--identity", help="stable consumer identity, independent of filesystem paths")
            command.add_argument("--output", help="explicit destination; defaults to in-place normalization")
    add_commands(groups)
    python = groups.add_parser("python", help="check, fix, or typecheck the complete Python inventory").add_subparsers(dest="action", required=True)
    for action in ("check", "fix", "typecheck"):
        python.add_parser(action).add_argument("--timeout", type=float, default=300, help="positive per-batch timeout in seconds (default: 300)")
    release_group = groups.add_parser("release", help="prepare, check, publish, and verify reviewed releases")
    _isolated_runtime_option(release_group)
    release_group.add_argument(
        "--runtime-policy", type=Path, help="independently approved runtime.json beside its wheels; requires --isolated-runtime and Python -I -B"
    )
    release_group.add_argument("--runtime-policy-sha256", help="independently trusted digest of the runtime policy")
    release = release_group.add_subparsers(dest="action", required=True)
    from research_repo_tools.release_interfaces import add_commands as add_release_assets
    from research_repo_tools.release_interfaces import add_evidence_commands
    from research_repo_tools.runtime_policy_cli import add_commands as add_runtime_commands

    add_release_assets(release)
    release.add_parser("cargo-fetch", help="fetch the release crate and all configured locked Cargo graphs with the managed toolchain")
    command = release.add_parser("cargo-handoff", help="prepare signing inputs from the Cargo archive already validated by CI")
    command.add_argument("--directory", required=True, type=Path, help="directory containing the validated PACKAGE-VERSION.crate")
    command.add_argument("--output", required=True, type=Path)
    command.add_argument("--github-output", required=True, type=Path)
    command = release.add_parser("cargo-target", help="read the manifest and package selected by the native publishing policy as JSON")
    command.add_argument("--github-env", type=Path, help="append RRT_CARGO_MANIFEST and RRT_CARGO_PACKAGE to a GitHub Actions environment file")
    command = release.add_parser("check")
    command.add_argument("tag", nargs="?", type=nonempty_argument, help="canonical stable tag; requires final metadata and release notes")
    command.add_argument("--final-release", action="store_true")
    command.add_argument("--previous-release")
    command = release.add_parser("compare-crate", help="compare the local Cargo dry-run archive with the immutable release attachment")
    command.add_argument("tag")
    command.add_argument("--target-dir", type=Path, required=True, help="target directory used by cargo publish --dry-run")
    dependencies = release.add_parser("dependencies", help="verify selected upstream pins, lock and installed bytes before release acquisition or publication")
    dependencies.add_argument("--progress", choices=("human", "json", "none"), default="human")
    release.add_parser("dependency-builds", help="rebuild configured source dependencies and authenticate their local wheel outputs")
    add_evidence_commands(release)
    command = release.add_parser(
        "gate",
        help="require reviewed exact-commit evidence for a published release event",
        description="Require exact-commit checks; report all pending, missing, unsuccessful or ambiguous results. Pending CI requires a manual retry after success.",
    )
    command.add_argument("tag")
    command.add_argument("--reuse-evidence", type=Path, help="revalidate a saved CI reuse approval under the configured opt-in policy")
    command.add_argument("--target", type=Path, help="original captured release target; must also match the published event")
    command.add_argument("--require-crate-asset", action="store_true", help="require the retained .crate with SHA-256 on the immutable release before upload")
    command = release.add_parser(
        "publish",
        help="approve a validated draft GitHub Release and trigger its publication workflow",
        description="Approve a validated draft. Ensure exclusive control of draft writers through confirmation. Wait for pending CI checks before invoking.",
    )
    _publish_arguments(command)
    command = release.add_parser("registry", help="require an absent or present exact registry version; never uploads")
    command.add_argument("tag")
    command.add_argument("--expect", choices=("absent", "present"), required=True)
    command = release.add_parser("reuse", help="verify a selected PR run for a squash release commit and save source-check approval evidence")
    command.add_argument("commit", help="full release commit SHA")
    command.add_argument("--attempt", type=int, required=True)
    command.add_argument("--output", type=Path, required=True, help="new approval file outside the reviewed checkout; never overwrite an existing selection")
    command.add_argument("--pull-request", type=int, required=True)
    command.add_argument("--run-id", type=int, required=True)
    add_runtime_commands(release)
    command = release.add_parser("update")
    command.add_argument("version")
    command.add_argument("--date")
    command.add_argument("--dry-run", action="store_true")
    command.add_argument("--final-release", action="store_true")
    command.add_argument("--first-release", action="store_true", help="require empty stable published history; prepare without a predecessor")
    command.add_argument("--offline", action="store_true", help="use reviewed first-release intent or an explicit previous release without GitHub")
    command.add_argument("--previous-release")
    command = release.add_parser("verify", help="verify the published GitHub Release/assets and exact registry version")
    command.add_argument("tag")
    command.add_argument("--attempts", type=int, default=1)
    command.add_argument("--interval", type=int, default=10)
    command.add_argument("--publication-only", action="store_true", help="verify GitHub and registry publication after the separate pre-upload dependency gate")
    command.add_argument("--target", type=Path, help="independently captured release target to preserve through final verification")
    command.add_argument("--require-crate-asset", action="store_true", help="compare the crates.io SHA-256 with the retained .crate on the immutable release")
    command = release.add_parser("visibility", help="check immutable GitHub publication and the exact registry version without a checkout")
    command.add_argument("tag")
    command.add_argument("--attempts", type=int, default=1)
    command.add_argument("--interval", type=int, default=10)
    command.add_argument("--package", required=True)
    command.add_argument("--registry", choices=("crates-io", "pypi"), required=True)
    command.add_argument("--repository", required=True, help="GitHub owner/name")
    command.add_argument("--required-asset", action="append", default=[], help="exact uploaded asset filename (repeatable)")
    command.add_argument("--target", type=Path, help="independently captured release target to preserve through final verification")
    from research_repo_tools.release_workflow import add_commands as add_workflow_commands

    add_workflow_commands(release)
    review = groups.add_parser("review", help="run an opt-in CodeRabbit review").add_subparsers(dest="action", required=True)
    command = review.add_parser("branch", help="review branch and local changes against a verified base", allow_abbrev=False)
    command.add_argument("--base", default="origin/main")
    command.add_argument("--pending", type=Path, help="new consent-state file outside the worktree; default: a temporary directory")
    command.add_argument("--timeout", type=float, help="positive seconds per invocation; default: no timeout")
    review.add_parser("deny", help="consume a pending quote without starting a review", allow_abbrev=False).add_argument("pending", type=Path)
    command = review.add_parser("resume", help="attempt one explicitly approved review; CodeRabbit cannot enforce the quoted cap", allow_abbrev=False)
    command.add_argument("pending", type=Path)
    command.add_argument("--approve", required=True, help="exact pending identity previously presented for approval")
    command.add_argument("--currency", required=True, help="independently confirmed ISO currency; never inferred from '$'")
    command.add_argument("--review-kind", required=True, choices=("initial", "incremental"))
    command.add_argument("--terms-source", required=True, help="where currency and review kind were independently confirmed")
    command.add_argument(
        "--accept-unenforced-quote", required=True, action="store_true", help="acknowledge the provider does not enforce the quoted cap or content snapshot"
    )
    command.add_argument("--timeout", type=float, help="positive seconds per invocation; default: no timeout")
    command = review.add_parser("uncommitted", help="review only staged, unstaged, and untracked changes", allow_abbrev=False)
    command.add_argument("--pending", type=Path, help="new consent-state file outside the worktree; default: a temporary directory")
    command.add_argument("--timeout", type=float, help="positive seconds per invocation; default: no timeout")
    sarif = groups.add_parser("sarif", help="filter and split consumer-selected SARIF runs").add_subparsers(dest="action", required=True)
    split = sarif.add_parser("split", help="publish a complete filtered SARIF generation")
    split.add_argument("source")
    split.add_argument("--github-output", type=Path, help="append SARIF_DIRECTORY, SARIF_HAS_UPLOADABLE_RUNS and SARIF_RUN_COUNT after publication")
    split.add_argument("--output", required=True, help="owned directory replaced as a complete generation")
    security = groups.add_parser("security", help="run managed native dependency and secret scanners").add_subparsers(dest="action", required=True)
    exceptions = security.add_parser("check-exceptions", help="compare a proposed Gitleaks policy to the current policy")
    exceptions.add_argument("candidate", help="path to the proposed Gitleaks configuration")
    exceptions.add_argument("--baseline", help="path to the baseline configuration; defaults to the current repository policy")
    exceptions.add_argument("--exclude", action="append", default=[], help="exclude this working-tree glob from both scans")
    findings = security.add_parser("findings", help="summarize existing redacted Gitleaks JSON reports")
    findings.add_argument("--reports", default="target/security", help="directory containing the Gitleaks report pair")
    osv = security.add_parser("osv", help="scan explicit tracked/nonignored uv.lock and Cargo.lock files")
    osv.add_argument("lockfiles", nargs="+")
    osv.add_argument("--output", type=nonempty_argument, default="target/security")
    osv.add_argument("--scanner-config")
    secrets = security.add_parser("secrets", help="scan full Git history and current tracked/nonignored files")
    secrets.add_argument("--exclude", action="append", default=[])
    secrets.add_argument("--include-verified-tukey", action="store_true", help="keep verified Criterion Tukey findings for comparison")
    secrets.add_argument("--output", type=nonempty_argument, default="target/security")
    secrets.add_argument("--scanner-config")
    semgrep = groups.add_parser("semgrep", help="validate consumer rules and fixtures").add_subparsers(dest="action", required=True)
    semgrep.add_parser("check-fixtures").add_argument("--rust-docs", action="store_true")
    semgrep.add_parser("check-reports", help="require current report bytes before upload").add_argument("--output", default="target/security/semgrep")
    scan = semgrep.add_parser("scan", help="scan explicit inventory with strict native reports")
    scan.add_argument("--batch-size", type=int)
    scan.add_argument("--exclude", action="append", default=[])
    scan.add_argument("--failure-reports", choices=("clear", "retain"))
    scan.add_argument("--include", action="append", required=True)
    scan.add_argument("--inline-suppressions", action=argparse.BooleanOptionalAction, default=None)
    scan.add_argument("--jobs", type=int)
    scan.add_argument("--output", default="target/security/semgrep")
    scan.add_argument("--report-category")
    scan.add_argument("--report-layout", choices=("aggregate", "numbered"))
    scan.add_argument("--rust-docs", action="store_true")
    scan.add_argument("--rustdoc-exclude", action="append", default=None)
    scan.add_argument("--rustdoc-include", action="append", default=None)
    scan.add_argument("--target-timeout", type=int)
    semgrep.add_parser("validate", help="validate local and selected shared rules with the verified scanner")
    groups.add_parser("setup", help="install Just and declared tools, configure PATH, and sync the locked environment")
    from research_repo_tools.changelog import TEMPLATES

    tectonic = groups.add_parser("tectonic", help="read-only native dependency discovery; provisioning stays consumer-owned").add_subparsers(
        dest="action", required=True
    )
    for action in ("discover", "export"):
        command = tectonic.add_parser(action)
        command.add_argument("--pkg-config", default="pkg-config")
        command.add_argument("--prefix", action="append", default=[], help="existing native prefix; may be repeated")
        if action == "discover":
            command.add_argument("--format", choices=("json", "shell"), default="json")
        else:
            _export_option(command)
    templates = groups.add_parser("templates", help="print or explicitly create shared package resources")
    templates.add_argument("name", choices=TEMPLATES)
    templates.add_argument("--owner")
    templates.add_argument("--repository")
    templates.add_argument("--dependency-bodies", choices=("concise", "preserve"), default="concise", help="body policy for the shared cliff.toml")
    templates.add_argument("--output", type=Path, help="create a new file; existing files are never overwritten")
    toolchain = groups.add_parser("toolchain", help="check, install, and select declared development tools").add_subparsers(dest="action", required=True)
    adoption = toolchain.add_parser("adopt", help="inherit the minimum from the exact executing shared package and reconcile consumer settings")
    mode = adoption.add_mutually_exclusive_group(required=True)
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--apply-plan", metavar="ID", help="apply the reviewed supplier workflow migration")
    mode.add_argument("--dry-run", action="store_true")
    check_tools = toolchain.add_parser("check", help="inspect installed tools without installing anything")
    check_tools.add_argument("--json", action="store_true")
    clean = toolchain.add_parser("clean", help="preview obsolete package-owned installations; --apply removes them")
    _clean_mode(clean)
    clean.add_argument("--keep-root", type=Path, action="append", default=[], help="also retain this consumer's pins (repeatable)")
    export_tools = toolchain.add_parser("export", help="verify tools and export their environment to GITHUB_ENV")
    _export_option(export_tools)
    toolchain.add_parser("python-check", help="check mandatory shared Python support and optional development mirrors without mutation")
    toolchain.add_parser("python-tools-check", help="check opt-in Python tool declarations, lock, and executable versions without changes")
    run_tools = toolchain.add_parser("run", help="run a command with verified managed tools; never installs")
    run_tools.add_argument("command", nargs=argparse.REMAINDER)
    toolchain.add_parser("supplier-workflows-check", help="verify declared workflow pins against the published project pin without editing files")
    sync_tools = toolchain.add_parser("sync", help="install and verify declared versions")
    sync_tools.add_argument("--dry-run", action="store_true")
    for selected_tools in (check_tools, export_tools, run_tools, sync_tools):
        selected_tools.add_argument("--tool", action="append", help="select an exact catalog name or cargo for minimal Rust/Cargo (repeatable)")
    toolchain.add_parser("sync-binaries", help="install and verify pinned release binaries without package synchronization or builds")
    toolchain.add_parser("upgrade", help="upgrade declared Cargo tools and release binaries, then publish verified pins").add_argument(
        "--dry-run", action="store_true"
    )
    validation = groups.add_parser("validation", help="run configured command and prerequisite checks").add_subparsers(dest="action", required=True)
    cargo_docs = validation.add_parser("cargo-docs", help="validate public library docs from the packaged crate on declared stable Rust")
    cargo_docs.add_argument("package", help="exact Cargo workspace package name")
    cargo_docs.add_argument("--cfg", action="append", default=[], help="explicit stable-compatible rustdoc cfg (repeatable)")
    feature_mode = cargo_docs.add_mutually_exclusive_group()
    feature_mode.add_argument("--all-features", action="store_true", help="enable all Cargo features")
    feature_mode.add_argument("--features", action="append", default=[], help="enable one Cargo feature (repeatable)")
    cargo_docs.add_argument("--no-default-features", action="store_true", help="disable default Cargo features")
    cargo_docs.add_argument("--target", help="installed Rust target triple (default: compiler host)")
    validation.add_parser("cargo-examples", help="discover, build and run Cargo examples with consumer policy").add_argument("configuration")
    validation.add_parser("cargo-metadata").add_argument("--package")
    cargo_package = validation.add_parser("cargo-package", help="verify clean locked Cargo publish dry runs with default and all features")
    cargo_package.add_argument("--package", help="Cargo package name (defaults to the release evidence policy)")
    cargo_package.add_argument("--output", type=Path, help="retain the common verified .crate in this directory")
    command = validation.add_parser("release-tests", help="run the declared ordinary or slow correctness inventory")
    command.add_argument("configuration")
    command.add_argument("stage", choices=("ordinary", "slow"))
    command.add_argument("--reuse", action="store_true", help="accept a passed suite with matching candidate and inputs")
    validation.add_parser("require").add_argument("names", nargs="+")
    command = validation.add_parser("run")
    command.add_argument("configuration")
    command.add_argument("names", nargs="*")
    zizmor = groups.add_parser("zizmor", help="audit workflows with the declared scanner and authentication policy").add_subparsers(
        dest="action", required=True
    )
    command = zizmor.add_parser("check", help="run local audits; report unauthenticated offline fallback")
    command.add_argument("--format", choices=("plain", "sarif"), default="plain")
    mode = command.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="disable authentication discovery and all online audits")
    mode.add_argument("--require-online", action="store_true", help="fail if authentication is unavailable; never downgrade")
    command.add_argument("paths", nargs="*", default=[".github"], help="local input paths relative to the consumer root (default: .github)")
    return result


def _publish_arguments(command: argparse.ArgumentParser) -> None:
    """Declare approval and evidence options shared with the maintainer recipe."""
    command.add_argument("tag")
    command.add_argument("--approve", action="store_true", required=True, help="explicit approval of the reviewed draft")
    command.add_argument("--reuse-evidence", type=Path, help="revalidate a saved CI reuse approval under the configured opt-in policy")
    command.add_argument("--target", type=Path, help="original captured draft target; never substitute a replacement release")
    command.add_argument("--asset-transfer", type=Path, help="require this complete staged batch as the exact reviewed asset inventory")
    command.add_argument("--transfer-sha256", help="independently retained digest of the complete staged batch")


def _reuse_payload(args: argparse.Namespace, settings: config.Config) -> bytes | None:
    """Load the bounded CI reuse approval for a release gate or publication."""
    if args.reuse_evidence is None:
        return None
    with settings.path(args.reuse_evidence).open("rb") as stream:
        payload = stream.read(1024 * 1024 + 1)
    if len(payload) > 1024 * 1024:
        raise ValueError("CI reuse approval exceeds the byte limit")
    return payload


class _TargetOptions(TypedDict, total=False):
    target: "ReleaseTarget"


def _target_options(target: ReleaseTarget | None) -> _TargetOptions:
    return {} if target is None else {"target": target}


def _publish(
    args: argparse.Namespace, settings: config.Config, target: ReleaseTarget | None, *, expected_assets: frozenset[tuple[str, int, int, str]] | None = None
) -> None:
    """Require every supplied source of reviewed asset identities to agree before publication."""
    from research_repo_tools import release_publishing

    reuse_payload = _reuse_payload(args, settings)
    if args.asset_transfer is not None or args.transfer_sha256 is not None:
        if args.asset_transfer is None or args.transfer_sha256 is None or target is None:
            raise ValueError("reviewed asset publication requires --asset-transfer, --transfer-sha256 and --target")
        from research_repo_tools.release_staging import _read, staged_inventory

        transfer = _read(settings.path(args.asset_transfer), 1024 * 1024)
        staged = staged_inventory(target, transfer, args.transfer_sha256)
        if expected_assets is not None and staged != expected_assets:
            raise ValueError("staged asset inventory differs from the signed draft inventory")
        expected_assets = staged
    if expected_assets is not None:
        release_publishing.publish_reviewed_release(settings, args.tag, reuse_evidence=reuse_payload, target=target, expected_assets=expected_assets)
    else:
        release_publishing.publish_reviewed_release(settings, args.tag, reuse_evidence=reuse_payload, **_target_options(target))


def _check_sarif_command_file(source: Path, destination: Path, command_file: Path) -> None:
    """Check output aliases and append access before replacing a SARIF generation."""
    from research_repo_tools.ci import _check_command_file
    from research_repo_tools.files import _paths_alias, _validate_distinct_paths, _walk_error

    _validate_distinct_paths((source, destination, command_file))
    if any(_paths_alias(destination, parent) for parent in command_file.absolute().parents):
        raise ValueError("SARIF command file must be outside the output directory")
    if any(character in str(destination) for character in "\0\r\n"):
        raise ValueError("SARIF directory command-file value must not contain NUL/CR/LF")
    _check_command_file(command_file)
    if not command_file.exists():
        if not os.access(command_file.parent, os.W_OK):
            raise PermissionError(f"cannot create SARIF command file: {command_file}")
        return
    if source.exists() and command_file.samefile(source):
        raise ValueError("SARIF command file must not alias the source")
    if destination.is_dir():
        for directory, _, filenames in destination.walk(on_error=_walk_error):
            for name in filenames:
                member = directory / name
                if stat.S_ISREG(member.stat().st_mode) and command_file.samefile(member):
                    raise ValueError("SARIF command file must not alias an output file")
    with command_file.open("r+b"):
        pass


def run(args: argparse.Namespace, settings: config.Config) -> int:
    """Dispatch a parsed command with the resolved consumer configuration and return its exit status."""
    if args.group == "clean":
        from research_repo_tools.cleanup import clean

        clean(settings, config_path=args.config, keep_roots=tuple(args.keep_root), dry_run=args.dry_run)
        return 0
    if args.group == "actions":
        policy = settings.path(args.policy)
        if args.action == "check":
            from research_repo_tools.action_checks import check

            return check(settings.root, policy, args.paths)
        if args.action == "allowlist":
            from research_repo_tools.workflow_allowlist import check

            return check(settings.root, policy, args.paths)
        from research_repo_tools.action_updates import update

        return update(
            settings.root,
            policy,
            args.paths,
            dry_run=args.dry_run,
            check=args.check,
            candidates=tuple(args.candidate),
            apply_plan=args.apply_plan,
            config_path=args.config,
        )
    if args.group == "python":
        from research_repo_tools.python_checks import run

        return run(settings, args.action, timeout=args.timeout)
    if args.group == "zizmor":
        from research_repo_tools.zizmor import check

        return check(settings, args.paths, output_format=args.format, offline=args.offline, require_online=args.require_online)
    if args.group == "validation":
        from research_repo_tools.validation import check_cargo_metadata, require_executables, run_checks

        if args.action == "cargo-docs":
            from dataclasses import asdict

            from research_repo_tools.cargo_docs import check_documentation

            evidence = check_documentation(
                settings.root,
                args.package,
                features=tuple(args.features),
                default_features=not args.no_default_features,
                all_features=args.all_features,
                cfg=tuple(args.cfg),
                target=args.target,
            )
            write_json_stdout(asdict(evidence), sort_keys=True)
        elif args.action == "cargo-examples":
            from research_repo_tools.cargo_examples import run_examples

            run_examples(settings.root, args.configuration)
        elif args.action == "cargo-metadata":
            check_cargo_metadata(settings.root, package=args.package)
        elif args.action == "cargo-package":
            from research_repo_tools.validation import check_cargo_package

            root = settings.root
            package = args.package
            if package is None:
                from research_repo_tools.release_workflow import cargo_target

                manifest, package = cargo_target(settings)
                root = (root / manifest).parent
            check_cargo_package(root, package, output=settings.path(args.output) if args.output is not None else None)
        elif args.action == "release-tests":
            from research_repo_tools.validation import release_tests

            release_tests(settings.root, args.configuration, args.stage, reuse=args.reuse)
        elif args.action == "require":
            require_executables(settings.root, tuple(args.names))
        else:
            run_checks(settings.root, args.configuration, tuple(args.names))
        return 0
    if args.group == "ci":
        from research_repo_tools.ci import export_environment

        export_environment(_export_file(args, settings), args.names)
        return 0
    if args.group == "files":
        from research_repo_tools.selection import run_selected, select_files

        if args.action == "check-lines":
            from research_repo_tools.text_lines import check_lines

            limit = args.limit if args.limit is not None else settings.text.line_limit
            if limit is None:
                raise ValueError("files check-lines requires --limit or text.line-limit")
            result = check_lines(
                settings.root,
                limit=limit,
                include=settings.text.include if args.include is None else args.include,
                exclude=settings.text.exclude if args.exclude is None else args.exclude,
            )
            for violation in result.violations:
                print(violation, file=sys.stderr)
            if not result.files:
                print("No matching files.")
            return int(bool(result.violations))
        if args.action == "list":
            separator = "\0" if args.null else "\n"
            names = select_files(settings.root, include=args.include, exclude=args.exclude)
            _write_stdout("".join(name + separator for name in names).encode("utf-8"))
        else:
            command = args.command[1:] if args.command[:1] == ["--"] else args.command
            count = run_selected(settings.root, command, include=args.include, exclude=args.exclude, batch_size=args.batch_size, timeout=args.timeout)
            if not count:
                print("No matching files.")
        return 0
    if args.group == "papers":
        from research_repo_tools.paper_dates import read_source_date
        from research_repo_tools.paper_pdf import PdfPolicy, check_pdf, normalize_pdf

        document = settings.papers.get(args.paper) if args.paper is not None else None
        if args.paper is not None and document is None:
            raise ValueError(f"unknown papers.documents declaration: {args.paper}")
        if args.action == "source-date":
            path = document.tex if document is not None else args.path
            print(read_source_date(settings.path(path)).source_date_epoch)
            return 0
        path = settings.path(document.pdf if document is not None else args.path)
        declared = document.policy if document is not None else PdfPolicy()
        policy = PdfPolicy(
            declared.min_pages if args.min_pages is None else args.min_pages,
            declared.required_text if args.require_text is None else tuple(args.require_text),
            declared.forbidden_text if args.forbid_text is None else tuple(args.forbid_text),
        )
        reference = args.reference if args.reference is not None else document.reference if document is not None else None
        reference = settings.path(reference) if reference is not None else None
        if args.action == "check":
            inspection = check_pdf(path, policy=policy, reference=reference)
        else:
            tex = args.tex if args.tex is not None else document.tex if document is not None else None
            identity = args.identity if args.identity is not None else document.identity if document is not None else None
            if tex is None or identity is None:
                raise ValueError("papers normalize requires --tex and --identity, or a named --paper declaration")
            if args.output == "":
                raise ValueError("--output must be a nonempty path")
            destination = settings.path(args.output) if args.output is not None else path
            inspection = normalize_pdf(path, tex=settings.path(tex), identity=identity, output=destination, policy=policy, reference=reference)
            path = destination
        print(f"OK {path}: {inspection.page_count} page(s)")
        return 0
    if args.group == "tectonic":
        from research_repo_tools.tectonic import discover_environment

        environment = discover_environment(pkg_config=settings.executable(args.pkg_config), prefixes=tuple(settings.path(path) for path in args.prefix))
        if args.action == "export":
            from research_repo_tools.ci import export_environment

            export_environment(_export_file(args, settings), sorted(environment), environment=environment)
        elif args.format == "json":
            write_json_stdout(environment, sort_keys=True)
        else:
            _write_stdout("".join(f"export {name}={shlex.quote(value)}\n" for name, value in sorted(environment.items())).encode("utf-8"))
        return 0
    if args.group == "performance":
        from research_repo_tools.performance import run

        return run(args, settings)
    if args.group == "notebooks":
        if args.action == "group":
            print(settings.notebooks.group)
            return 0
        from research_repo_tools import notebooks

        if args.action == "sync":
            notebooks.sync(settings)
            return 0
        if args.action == "launch":
            from research_repo_tools.notebook_workflows import launch

            return launch(settings, notebook=args.notebook, browser=args.browser, scratch_dir=args.scratch_dir)
        if args.action == "reset":
            from research_repo_tools.notebook_workflows import reset

            reset(settings, [Path(path) for path in args.files], revision=args.revision, apply=args.apply)
            return 0
        paths = [settings.path(path) for path in args.files]
        if args.action == "advise":
            from research_repo_tools.notebook_advice import advise

            return advise(settings, paths, strict=args.strict, timeout=args.timeout)
        elif args.action == "check":
            notebooks.check(paths, outputs=settings.notebooks.outputs)
        elif args.action == "clear":
            notebooks.clear(paths)
        elif args.action == "inspect":
            from research_repo_tools.notebook_inspect import inspect

            inspect(paths, preview=not args.no_preview, as_json=args.json)
        elif args.action == "lint":
            from research_repo_tools.notebook_lint import lint

            return lint(settings, paths, timeout=args.timeout, id_pattern=args.id_pattern)
        else:
            return notebooks.execute(settings, paths, cwd=args.cwd, output_dir=args.output_dir, timeout=args.timeout)
        return 0
    if args.group == "setup":
        from research_repo_tools import toolchain, toolchain_config, toolchain_setup

        toolchain_setup.setup(toolchain.Runtime(toolchain_config.load(settings)))
        return 0
    if args.group == "toolchain":
        from research_repo_tools import toolchain, toolchain_config

        if args.action == "python-check":
            from research_repo_tools.python_checks import check_project

            check_project(settings)
            return 0

        if args.action == "python-tools-check":
            if settings.toolchain.inherit_python_tools:
                from research_repo_tools.python_tools import check

                check(settings.root)
            return 0

        if args.action == "supplier-workflows-check":
            from research_repo_tools import supplier_workflows

            return supplier_workflows.check(settings)
        if args.action == "adopt":
            from research_repo_tools import files, supplier_workflows
            from research_repo_tools.python_adoption import apply_python_adoption, plan_python_adoption

            plan = plan_python_adoption(settings)
            print(f"Shared package {plan.baseline.package_version}: Python {plan.tools.python}; requirement {plan.baseline.requirement}")
            originals, replacements = dict(plan.originals), dict(plan.replacements)
            for path in plan.changed_paths:
                print(console_text(f"{'Would update' if args.dry_run else 'Update'}: {path}", sys.stdout))
                if args.dry_run:
                    diff = files._text_diff(originals[path], replacements[path], fromfile=path, tofile=path)
                    print(console_text(diff, sys.stdout), end="")
            supplier_workflows.review(settings, originals, replacements, dry_run=args.dry_run, apply_plan=args.apply_plan)
            if not args.dry_run:
                apply_python_adoption(plan)
            return 0

        if args.action == "clean":
            from research_repo_tools.toolchain_clean import apply_clean, plan_clean, print_plan

            plan = plan_clean(settings, keep_roots=tuple(args.keep_root))
            print_plan(plan)
            if args.apply:
                apply_clean(plan, config.load(args.config, args.root))
                print(f"Removed {len(plan.removals)} obsolete installations.")
            else:
                print("Preview only; pass --apply to remove the listed installations. Use --keep-root for other consumers sharing this store.")
            return 0

        if args.action == "upgrade":
            from research_repo_tools.toolchain_upgrade import upgrade

            upgrade(settings, source=args.config, dry_run=args.dry_run)
            return 0
        selected_tools = getattr(args, "tool", None)
        if selected_tools is None and args.action == "check":
            import tomllib

            from research_repo_tools.dependencies import setup_dev_group

            setup_dev_group(tomllib.loads((settings.root / "pyproject.toml").read_text(encoding="utf-8")))
        if selected_tools is None and settings.toolchain.inherit_python_tools and args.action in {"check", "export", "run"}:
            from research_repo_tools.python_tools import check

            check(settings.root)
        plan = toolchain_config.load(settings)
        runtime = toolchain.Runtime(plan) if selected_tools is None else toolchain.Runtime(plan, tools=selected_tools)
        if args.action == "sync-binaries":
            return 0 if toolchain.report(runtime.sync_binaries()) else 1
        if args.action == "export":
            runtime.export_environment(_export_file(args, settings))
            return 0
        if args.action == "run":
            return toolchain.run_command(runtime, args.command)
        if args.action == "sync" and not args.dry_run:
            runtime.sync()
        statuses = runtime.inspect()
        if args.action == "check" and settings.toolchain.inherit_rust and (selected_tools is None or runtime.plan.rust is not None):
            expected = toolchain_config.shared_rust_channel()
            actual = plan.rust.channel if plan.rust is not None else "missing"
            if actual != expected:
                statuses.append(toolchain.Status("rust-toolchain.toml", expected, actual, str(settings.root / "rust-toolchain.toml"), False))
            if settings.toolchain.inherit_rust_msrv:
                from research_repo_tools import rust_msrv

                msrv = rust_msrv.select(settings)
                cargo = msrv.inputs["Cargo.toml"]
                for (name, owner), version in msrv.cargo.items():
                    if version != expected:
                        statuses.append(toolchain.Status(f"{name} {owner}.rust-version", expected, version, str(settings.root / name), False))
                for name, version in msrv.conflicts(expected).items():
                    statuses.append(toolchain.Status(f"{name} msrv", expected, version, str(settings.root / name), False))
            else:
                cargo = toolchain_config.root_cargo_manifest(settings.root)
            drift = toolchain_config.trim_paths_drift(cargo, expected)
            # With MSRV inheritance the exact supplier pin is already reported above.
            if not settings.toolchain.inherit_rust_msrv:
                for owner, version in drift.minimums.items():
                    statuses.append(
                        toolchain.Status(
                            f"Cargo.toml {owner}.rust-version", toolchain_config.TRIM_PATHS_REQUIREMENT, version, str(settings.root / "Cargo.toml"), False
                        )
                    )
            for name, value in drift.profiles.items():
                statuses.append(
                    toolchain.Status(
                        f"Cargo.toml profile.{name}.trim-paths",
                        toolchain_config.RUST_TRIM_PATHS,
                        "missing" if value is None else value,
                        str(settings.root / "Cargo.toml"),
                        False,
                    )
                )
        ok = toolchain.report(statuses, json_output=getattr(args, "json", False))
        if args.action == "sync" and args.dry_run and not ok:
            print("Dry run: FAIL entries need installation or prerequisite repair; no changes made.")
            return 0
        return 0 if ok else 1
    if args.group == "docs":
        from research_repo_tools.markdown_lines import main

        return main([str(settings.path(path)) for path in args.files])
    if args.group == "coverage":
        if args.action == "clean":
            from research_repo_tools.coverage_clean import apply_clean, plan_clean, print_plan

            plan = plan_clean(settings.root)
            print_plan(plan)
            if args.apply:
                apply_clean(plan)
                print(f"Removed {len(plan.removals)} coverage entries.")
            else:
                print("Preview only; stop coverage writers and pass --apply to remove the listed entries.")
            return 0
        from research_repo_tools.coverage import run_report

        return run_report(args, root=settings.root)
    if args.group == "templates":
        from research_repo_tools.changelog import template, write_template

        rendered = template(args.name, owner=args.owner, repository=args.repository, dependency_bodies=args.dependency_bodies)
        if args.output:
            write_template(settings.path(args.output), rendered)
        else:
            _write_stdout(rendered.encode("utf-8"))
        return 0
    if args.group == "sarif":
        from research_repo_tools.ci import export_environment
        from research_repo_tools.sarif import split
        from research_repo_tools.scanner_output import _check_report_paths, _print

        if settings.sarif is None:
            raise ValueError("sarif split requires explicit sarif.drivers configuration")
        source, destination = settings.path(args.source), settings.path(args.output)
        command_file = None if args.github_output is None else settings.path(args.github_output)
        _check_report_paths(destination, root=settings.root, inputs=(args.config or settings.root / "pyproject.toml",), sidecar=command_file)
        if command_file is not None:
            _check_sarif_command_file(source, destination, command_file)
        outputs = split(source, destination, settings.sarif)
        if command_file is not None:
            export_environment(
                command_file,
                ("SARIF_DIRECTORY", "SARIF_HAS_UPLOADABLE_RUNS", "SARIF_RUN_COUNT"),
                environment={
                    "SARIF_DIRECTORY": str(destination),
                    "SARIF_HAS_UPLOADABLE_RUNS": "true" if outputs else "false",
                    "SARIF_RUN_COUNT": str(len(outputs)),
                },
            )
        for output in outputs:
            _print(f"Published {destination / output.filename} with category {output.category}")
        _print(f"Published {len(outputs)} uploadable SARIF run(s)")
        return 0
    if args.group == "security":
        from research_repo_tools import security

        if args.action == "check-exceptions":
            security.check_secret_exceptions(settings, args.candidate, baseline=args.baseline, exclude=tuple(args.exclude))
            return 0
        if args.action == "findings":
            security.show_secret_findings(settings, reports=args.reports)
            return 0
        if args.action == "osv":
            return security.scan_osv(settings, tuple(args.lockfiles), output=args.output, configuration=args.scanner_config)
        return security.scan_secrets(
            settings, output=args.output, configuration=args.scanner_config, exclude=tuple(args.exclude), include_verified_tukey=args.include_verified_tukey
        )
    if args.group == "semgrep":
        if args.action == "validate":
            from research_repo_tools.semgrep_tool import validate

            return validate(settings)
        if args.action == "check-reports":
            from research_repo_tools.semgrep_scan import require_current_reports

            require_current_reports(settings.path(args.output))
            return 0
        from research_repo_tools.semgrep_scan import check_documentation_fixtures, scan

        if args.action == "scan":
            if args.config is not None:
                from research_repo_tools.scanner_output import _check_report_paths
                from research_repo_tools.semgrep_scan import _attempt_path

                destination = settings.path(args.output)
                _check_report_paths(destination, root=settings.root, inputs=(args.config,), sidecar=_attempt_path(destination))
            return scan(
                settings,
                include=tuple(args.include),
                exclude=tuple(args.exclude),
                output=args.output,
                rust_docs=args.rust_docs,
                batch_size=args.batch_size,
                failure_reports=args.failure_reports,
                inline_suppressions=args.inline_suppressions,
                jobs=args.jobs,
                report_category=args.report_category,
                report_layout=args.report_layout,
                rustdoc_include=None if args.rustdoc_include is None else tuple(args.rustdoc_include),
                rustdoc_exclude=None if args.rustdoc_exclude is None else tuple(args.rustdoc_exclude),
                target_timeout=args.target_timeout,
            )
        if args.rust_docs:
            return check_documentation_fixtures(settings)
        from research_repo_tools.semgrep import check

        return check(settings)
    if args.group == "deps":
        deps = settings.deps
        if args.action == "verify-artifact":
            from research_repo_tools.dependency_artifacts import verify_locked_archive

            path = settings.path(args.archive)
            digest = verify_locked_archive(settings.root, args.package, args.version, path)
            print(f"Verified {args.package} {args.version} archive {path.name} (SHA-256 {digest}).")
            return 0
        if args.action == "source":
            from research_repo_tools.dependency_workflows import apply_source, plan_source

            plan = plan_source(settings.root, args.name)
            print(plan.diff(), end="")
            if args.apply:
                apply_source(plan)
                print("Applied verified dependency source and lock. Revalidate downstream checks and release evidence.")
            return 0
        if args.action == "update-uv":
            from research_repo_tools.uv_update import update

            update(settings.root, uv=settings.executable(deps.uv), dry_run=args.dry_run)
            return 0
        if args.action == "update-python":
            from research_repo_tools.dependencies import main

            if (args.dry_run or args.apply_plan is not None) and args.adopt_supplier is None:
                raise ValueError("--dry-run and --apply-plan require --adopt-supplier SOURCE")
            if args.promote is None and (args.promotion_versions or args.promotion_prereleases):
                raise ValueError("promotion options require --promote SOURCE")
            if args.all_projects or args.adopt_supplier is not None or args.promote is not None:
                from research_repo_tools.python_updates import update

                return update(
                    settings,
                    adopt_supplier=args.adopt_supplier,
                    dry_run=args.dry_run,
                    apply_plan=args.apply_plan,
                    promote=args.promote,
                    versions=args.promotion_versions,
                    prereleases=args.promotion_prereleases,
                    config_path=args.config,
                )
            if settings.toolchain.inherit_python_tools:
                from research_repo_tools.python_tools import check

                check(settings.root, executables=False)
            return main(
                [
                    "--pyproject",
                    str(settings.path(deps.pyproject)),
                    "--uv-executable",
                    settings.executable(deps.uv),
                ],
                toolchain=settings.toolchain,
                policy_root=settings.root,
            )
        from research_repo_tools.tool_pins import check_uv, update

        if args.action == "check-uv":
            version = check_uv(executable=settings.executable(deps.uv if args.uv_executable is None else args.uv_executable), output=args.output)
            print(f"uv {version} satisfies the stable X.Y.Z contract")
            return 0

        changes = update(
            settings.path(deps.justfile),
            deps.tools,
            uv=settings.executable(deps.uv),
            owners=deps.tool_owners,
            dry_run=args.dry_run,
        )
        for pin, (old, new) in changes.items():
            print(f"{pin}: {old} -> {new}")
        return 0
    if args.group == "review":
        from research_repo_tools import review

        if args.action == "deny":
            return review.report(review.deny(settings.path(args.pending)))
        if args.action == "resume":
            from research_repo_tools.review_protocol import ReviewApproval

            approval = ReviewApproval(args.approve, args.currency, args.review_kind, args.terms_source, args.accept_unenforced_quote)
            return review.report(review.resume(settings.path(args.pending), approval, timeout=args.timeout))
        pending = settings.path(args.pending) if args.pending is not None else None
        return review.run(settings.root, base=args.base if args.action == "branch" else None, pending_path=pending, timeout=args.timeout)
    if args.group == "release":
        if args.action == "cargo-fetch":
            from research_repo_tools.release_workflow import cargo_fetch

            return cargo_fetch(settings)
        if args.action == "cargo-handoff":
            from research_repo_tools.cargo_handoff import prepare_cargo_handoff

            prepare_cargo_handoff(settings, settings.path(args.directory), settings.path(args.output), settings.path(args.github_output))
            return 0
        if args.action == "cargo-target":
            from research_repo_tools.ci import export_environment
            from research_repo_tools.release_workflow import cargo_target

            manifest, package = cargo_target(settings)
            if args.github_env is None:
                write_json_stdout({"manifest": manifest, "package": package})
            else:
                environment = {"RRT_CARGO_MANIFEST": manifest, "RRT_CARGO_PACKAGE": package}
                export_environment(settings.path(args.github_env), tuple(environment), environment=environment)
            return 0
        if args.action == "workflow":
            from research_repo_tools.release_workflow import run_workflow

            run_workflow(settings, args)
            return 0
        if args.action == "runtime":
            from research_repo_tools.runtime_policy_cli import run as run_runtime

            return run_runtime(args, settings)
        if args.action == "dependency-builds":
            from research_repo_tools.dependency_builds import prepare_dependency_builds

            wheels = prepare_dependency_builds(settings.root)
            print(f"Prepared {len(wheels)} authenticated local dependency builds.")
            return 0
        if args.action == "dependencies":
            from research_repo_tools.dependency_progress import DependencyProgress
            from research_repo_tools.dependency_provenance import check_release_dependencies

            identities = check_release_dependencies(
                settings.root, packages=settings.release.published_dependencies, progress=DependencyProgress(mode=args.progress)
            )
            print(f"Verified {len(identities)} published upstream dependencies.")
            return 0
        if args.action in {"assets", "evidence"}:
            from research_repo_tools.release_interfaces import run

            return run(args, settings)
        from research_repo_tools import release_publishing

        if args.action == "reuse":
            from research_repo_tools._git_checkout import _in_checkout
            from research_repo_tools.files import _publish_new_file
            from research_repo_tools.release_reuse import verify_ci_reuse

            publishing = release_publishing._settings(settings)
            if publishing.reuse is None:
                raise ValueError("configure publishing.reuse before selecting CI evidence")
            output = settings.path(args.output)
            if _in_checkout(output, settings.root.resolve()):
                raise ValueError("save CI reuse approval outside the reviewed checkout; publication requires a clean checkout")
            output = output.parent.resolve(strict=True) / output.name
            if os.path.lexists(output):
                raise FileExistsError(f"CI reuse approval output already exists: {output}")
            payload = verify_ci_reuse(
                publishing.reuse,
                args.commit,
                lambda endpoint: release_publishing._api(settings.root, publishing.repository, endpoint),
                pull_request=args.pull_request,
                run_id=args.run_id,
                attempt=args.attempt,
            )
            _publish_new_file(output, payload)
            print("Saved verified CI reuse selection; revalidate it with --reuse-evidence at the release gate.")
            return 0
        target = None
        if args.action in {"gate", "publish", "verify", "visibility"} and args.target is not None:
            from research_repo_tools.release_assets import _read_target

            target = _read_target(settings.path(args.target))
        if args.action == "compare-crate":
            release_publishing._compare_crate(settings, args.tag, settings.path(args.target_dir))
            return 0
        if args.action == "gate":
            from research_repo_tools.evidence import _load_json

            if os.environ.get("GITHUB_EVENT_NAME") != "release" or os.environ.get("GITHUB_REPOSITORY") != release_publishing._settings(settings).repository:
                raise ValueError("release gate requires the configured repository's GitHub release event")
            event_file = os.environ.get("GITHUB_EVENT_PATH")
            if event_file in (None, ""):
                raise ValueError("release gate requires GITHUB_EVENT_PATH")
            with Path(event_file).open("rb") as stream:
                payload = stream.read(1024 * 1024 + 1)
            if len(payload) > 1024 * 1024:
                raise ValueError("release event exceeds the byte limit")
            event = release_publishing.validate_event(
                _load_json(payload, "GitHub release event"), os.environ["GITHUB_REPOSITORY"], os.environ.get("GITHUB_SHA", ""), os.environ.get("GITHUB_REF", "")
            )
            release_publishing.check_reviewed_release(
                settings,
                args.tag,
                event=event,
                reuse_evidence=_reuse_payload(args, settings),
                require_crate_asset=args.require_crate_asset,
                **_target_options(target),
            )
            return 0
        if args.action == "publish":
            _publish(args, settings, target)
            return 0
        if args.action == "registry":
            from research_repo_tools.registry import lookup_version

            publishing = release_publishing._settings(settings)
            result = lookup_version(publishing.registry_destination, publishing.package, release_publishing._tag(args.tag))
            if result.present != (args.expect == "present"):
                raise ValueError(f"registry version is {'already present; inspect before retrying uploads' if result.present else 'not yet visible'}")
            return 0
        if args.action == "verify":
            verify = release_publishing._verify_configured_publication if args.publication_only else release_publishing.verify_publication
            verify(settings, args.tag, attempts=args.attempts, interval=args.interval, target=target, require_crate_asset=args.require_crate_asset)
            print(f"Verified published GitHub Release and registry version {args.tag}.")
            return 0
        if args.action == "visibility":
            result = release_publishing.verify_publication_visibility(
                settings.root,
                args.repository,
                args.tag,
                registry=args.registry,
                package=args.package,
                required_assets=tuple(args.required_asset),
                attempts=args.attempts,
                interval=args.interval,
                target=target,
            )
            print(f"Verified immutable GitHub release and {result.registry} package {result.package} {result.version}.")
            if result.checksum is not None:
                print(f"Registry archive SHA-256 {result.checksum}")
            return 0
        if args.action == "check" and args.tag is not None:
            release_publishing.check_metadata(settings, args.tag, previous_tag=args.previous_release)
            print(f"Ready to validate packages for {args.tag}.")
            return 0
        from research_repo_tools import release_metadata, update_release

        policy = release_metadata.configured_metadata_policy(settings)
        if args.final_release:
            policy = replace(policy, final_changelog=True)
        if args.action == "check":
            return release_metadata.check(settings.root, policy=policy, previous_tag=args.previous_release)
        if not args.version:
            raise ValueError("release update requires a target version")
        from research_repo_tools.release_discovery import normalize_tag

        if policy.tag_policy == "canonical-stable" and args.version != normalize_tag(args.version):
            raise ValueError("release tag must use canonical stable vX.Y.Z form")
        summary = update_release.update_release_version(
            settings.root,
            normalize_tag(args.version),
            previous_tag=args.previous_release,
            release_date=args.date,
            dry_run=args.dry_run,
            policy=policy,
            first_release=args.first_release,
            offline=args.offline,
        )
        for path in summary.changed_paths:
            print(f"{'Would update' if args.dry_run else 'Updated'}: {path.relative_to(settings.root)}")
        return 0
    if args.group == "changelog":
        from research_repo_tools import archive_changelog, changelog, postprocess_changelog

        path = settings.root / "CHANGELOG.md"
        if args.action == "check":
            changelog.check(settings)
            return 0
        if args.action == "rebuild":
            _write_stdout(changelog.rebuild(settings, tag=args.tag, released=args.date, apply=args.apply).encode("utf-8"))
            return 0
        if args.action == "generate":
            rendered = changelog.generate(settings, tag=args.tag, released=args.date, dry_run=args.dry_run)
            if args.dry_run:
                _write_stdout(rendered.encode("utf-8"))
            return 0
        if args.action == "archive":
            archive_changelog.archive_changelog(path, settings.root / "docs/archives/changelog")
            return 0
        if args.action == "normalize":
            formatter = settings.path(settings.changelog.formatter) if settings.changelog.formatter is not None else None
            postprocess_changelog.postprocess(path, formatter=formatter)
            return 0
        if args.action == "notes":
            notes, _source, _heading = changelog.notes(settings, args.tag)
            _write_stdout(notes.encode("utf-8"))
            return 0
        commit, body = changelog.tag_with_preflight(
            settings,
            args.tag,
            acceptance=args.acceptance,
            commit=args.commit,
            isolated_runtime=args.isolated_runtime,
            force=args.force,
            dry_run=args.dry_run,
            explicit_root=args.root is not None,
            config_file=args.config,
        )
        if args.dry_run:
            _write_stdout(body.encode("utf-8"))
        else:
            print(f"Created local annotated tag {args.tag} at {commit}")
            print(body, end="")
        return 0
    raise ValueError(f"unknown command group: {args.group}")


def _report_failure(args: argparse.Namespace, error: Exception) -> None:
    """Redact expected failures once, preserving grouped recovery details."""
    terse = args.group == "deps" and not isinstance(error, ExceptionGroup)
    detail = workflow_diagnostic(format_exception_diagnostics(error), single_line=terse)
    if args.group == "release" and args.action == "evidence" and getattr(args, "format", None) == "summary":
        detail += (
            "\nRelease evidence was not accepted. Check the reported paths, exact commit and original trusted handoffs. "
            "Wait for pending CI; resolve missing/expired artifacts through the complete-run recovery procedure. "
            "Changed measured inputs require a new acquisition; changed approval selections require explicit review."
        )
    print(f"research-repo-tools: {detail}", file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    """Run argv without the program name, or use the process arguments when argv is None.

    Return the command's exit status and write diagnostics to stderr. Argument
    parsing raises SystemExit for help, version information and usage errors.
    """
    # Reporting a completed mutation must not fail on an unencodable path.
    # Preserve the encoding and restore caller-owned stream policies on exit.
    with ExitStack() as streams:
        for stream in (sys.stdout, sys.stderr):
            if isinstance(stream, TextIOWrapper):
                streams.callback(stream.reconfigure, errors=stream.errors)
                stream.reconfigure(errors="backslashreplace")
        args = parser().parse_args(argv)
        try:
            if args.group in {"release", "performance"} or (args.group == "changelog" and args.action == "tag"):
                from research_repo_tools._registry_requests import registry_timeout

                registry_timeout()
            settings = config.load(args.config, args.root)
            runtime_policy = None
            runtime_artifacts = None
            if args.group == "release" and (args.runtime_policy is not None or args.runtime_policy_sha256 is not None):
                from research_repo_tools.dependency_build_receipts import read_regular
                from research_repo_tools.runtime_policy import MAX_POLICY_BYTES, parse_runtime_policy

                if not args.isolated_runtime or args.runtime_policy is None or args.runtime_policy_sha256 is None:
                    raise ValueError("--runtime-policy and --runtime-policy-sha256 require each other and --isolated-runtime")
                policy_path = settings.path(args.runtime_policy)
                runtime_policy = parse_runtime_policy(read_regular(policy_path, MAX_POLICY_BYTES), expected_sha256=args.runtime_policy_sha256)
                runtime_artifacts = policy_path.parent
            if getattr(args, "isolated_runtime", False):
                from research_repo_tools.release_runtime import isolated_release_runtime

                checkout = getattr(args, "checkout", None)
                if checkout is not None:
                    checkout = settings.path(checkout)
                streams.enter_context(isolated_release_runtime(settings, checkout=checkout, policy=runtime_policy, artifacts=runtime_artifacts))
            return run(args, settings)
        except ExceptionGroup as error:
            expected, unexpected = error.split(_COMMAND_ERRORS)
            if expected is not None:
                _report_failure(args, expected)
            if unexpected is not None:
                raise unexpected from None
            return 1
        except _COMMAND_ERRORS as error:
            _report_failure(args, error)
            return 1


def _flush_stdout() -> None:
    """Flush process output and prevent a second failed flush at interpreter shutdown."""
    try:
        sys.stdout.flush()
    except OSError:
        # Windows can report a closed pipe as EINVAL. Handle the failed stream
        # here so neither its errno nor its buffer size determines the exit code.
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
        raise


def entrypoint() -> int:
    """Handle process interruption and early pipeline closure at the executable boundary."""
    try:
        try:
            return main()
        finally:
            _flush_stdout()
    except BrokenPipeError:
        return 1
    except OSError as error:
        print(f"research-repo-tools: {workflow_diagnostic(format_exception_diagnostics(error))}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("research-repo-tools: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(entrypoint())
