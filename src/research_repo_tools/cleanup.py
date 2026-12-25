"""Aggregate cleanup with one preview contract and a shared uv cache."""

import os
import subprocess
import sys
from pathlib import Path

from research_repo_tools import config, coverage_clean, review_clean, toolchain_clean
from research_repo_tools._console import console_text
from research_repo_tools._diagnostics import redact_credentials
from research_repo_tools.process import ExecutableNotFoundError, run_command


def _prune(settings: config.Config) -> None:
    uv = settings.executable(settings.deps.uv)
    env = dict(os.environ)
    env.setdefault("UV_LOCK_TIMEOUT", "5")
    try:
        result = run_command(uv, ["cache", "prune"], cwd=settings.root, env=env, check=False, errors="replace", timeout=600)
    except (ExecutableNotFoundError, OSError, subprocess.TimeoutExpired) as error:
        reason = redact_credentials(str(error))
        raise RuntimeError(f"Shared uv cache unavailable or busy. Check uv and retry after other uv processes exit. {reason}") from error
    for stream, output in ((sys.stdout, result.stdout), (sys.stderr, result.stderr)):
        if output:
            print(console_text(redact_credentials(output), stream), file=stream)
    if result.returncode:
        raise RuntimeError("Shared uv cache busy or unavailable. Check uv diagnostics and retry after other uv processes exit.")


def clean(settings: config.Config, *, config_path: Path | None, keep_roots: tuple[Path, ...], dry_run: bool) -> None:
    """Check all local inventories before any deletion. Leave cache selection to uv."""
    coverage = coverage_clean.plan_clean(settings.root)
    tools = toolchain_clean.plan_clean(settings, keep_roots=keep_roots)
    reviews = review_clean.plan_clean(tools.home)
    coverage_clean.print_plan(coverage)
    toolchain_clean.print_plan(tools)
    for review in reviews:
        print(console_text(f"Would remove review: {review.path}", sys.stdout))
    print("Shared uv cache across projects: uv cache prune selects unused entries and cached environments at execution time.")
    if dry_run:
        print("Preview only. Stop writers before cleanup. Use --keep-root for other consumers' tool pins.")
        return
    if coverage_clean.plan_clean(settings.root) != coverage:
        raise ValueError("coverage inventory changed. Stop coverage writers and preview again")
    toolchain_clean.apply_clean(tools, config.load(config_path, settings.root))
    print(f"Removed {len(tools.removals)} obsolete installations.")
    coverage_clean.apply_clean(coverage)
    print(f"Removed {len(coverage.removals)} coverage entries.")
    review_clean.apply_clean(reviews)
    _prune(settings)
