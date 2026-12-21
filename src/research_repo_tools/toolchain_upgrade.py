"""Explicit Cargo upgrades: resolve first, verify installations, then publish pins."""

import sys
import tomllib
import urllib.request
from dataclasses import replace
from pathlib import Path

from research_repo_tools import config, files, toolchain, toolchain_config
from research_repo_tools._http import open_https
from research_repo_tools.prebuilt_tools import release_metadata
from research_repo_tools.release_validation import parse_release_json
from research_repo_tools.toml_source import replace_string
from research_repo_tools.tool_pins import SEMVER

INDEX_LIMIT = 16 * 1024 * 1024


def precedence(version: str) -> tuple[int, int, int, bool]:
    """Compare stable candidates with a canonical declared pin, ignoring builds."""
    core = version.split("+", 1)[0]
    release, _, prerelease = core.partition("-")
    major, minor, patch = map(int, release.split("."))
    return major, minor, patch, not prerelease


def latest_stable(package: str) -> str:
    """Read only the declared package's crates.io sparse-index entry."""
    if package not in toolchain_config.CARGO_TOOLS:
        raise ValueError(f"unsupported Cargo tool {package!r}")
    request = urllib.request.Request(
        f"https://index.crates.io/{package[:2]}/{package[2:4]}/{package}",
        headers={"User-Agent": "research-repo-tools (https://github.com/acgetchell/research-repo-tools)"},
    )
    with open_https(request, timeout=30) as response:
        if response.status != 200 or response.getheader("Content-Range") is not None:
            raise ValueError(f"incomplete registry entry for {package}")
        payload = response.read(INDEX_LIMIT + 1)
        if len(payload) > INDEX_LIMIT:
            raise ValueError(f"registry entry for {package} exceeds {INDEX_LIMIT} bytes")
        # A bounded HTTPResponse.read can return a prefix ending on a valid record.
        if response.length is not None and response.length > 0:
            raise ValueError(f"incomplete registry entry for {package}")
    candidates: list[str] = []
    for line in payload.splitlines():
        entry = parse_release_json(line)
        if (
            not isinstance(entry, dict)
            or entry.get("name") != package
            or not isinstance(version := entry.get("vers"), str)
            or SEMVER.fullmatch(version) is None
            or type(entry.get("yanked")) is not bool
        ):
            raise ValueError(f"malformed registry version for {package}")
        if not entry["yanked"] and "-" not in version.split("+", 1)[0]:
            candidates.append(version)
    if not candidates:
        raise ValueError(f"no non-yanked stable release found for {package}")
    return max(candidates, key=lambda version: (precedence(version), version))


def upgrade(settings: config.Config, *, source: Path | None = None, dry_run: bool = False) -> None:
    """Leave authoritative pins unchanged unless every candidate is installed."""
    plan = toolchain_config.load(settings)
    current = toolchain.Runtime(plan)
    uv = current.uv_status()
    if not uv.ok:
        raise ValueError(f"uv {plan.uv} must be installed before Cargo upgrades; found {uv.actual}; no changes made")
    # The selected filename determines the config schema even when it is a
    # symlink to a differently named target. Guarded publication preserves the link.
    source = (source or settings.root / "pyproject.toml").absolute()
    original = source.read_bytes()
    # Ensure the source being rewritten actually supplied these declarations.
    if config.load(source, settings.root).toolchain != settings.toolchain:
        raise ValueError("Cargo declarations differ from the configuration source; reload and retry")
    text = original.decode("utf-8")
    table = "tool.research-repo-tools.toolchain.cargo" if source.name == "pyproject.toml" else "toolchain.cargo"
    selected = []
    for tool in plan.cargo:
        proposed = latest_stable(tool.package)
        if SEMVER.fullmatch(proposed) is None or "-" in proposed.split("+", 1)[0]:
            raise ValueError(f"expected a canonical stable registry version for {tool.package}: {proposed}")
        if precedence(proposed) > precedence(tool.version):
            text = replace_string(text, table, tool.package, proposed)
            selected.append(replace(tool, version=proposed))
        else:
            selected.append(tool)
    changes = [(old, new) for old, new in zip(plan.cargo, selected, strict=True) if old != new]
    binaries = []
    binary_table = table.removesuffix("cargo") + "binaries"
    for tool in plan.binaries:
        proposed = release_metadata(tool.name, "latest")["tag_name"].removeprefix("v")
        if precedence(proposed) > precedence(tool.version):
            text = replace_string(text, binary_table, tool.name, proposed)
            binaries.append(replace(tool, version=proposed))
        else:
            binaries.append(tool)
    binary_changes = [(old, new) for old, new in zip(plan.binaries, binaries, strict=True) if old != new]
    for old, new in changes:
        print(f"{old.package}: {old.version} -> {new.version}", flush=True)
    for old, new in binary_changes:
        print(f"{old.name}: {old.version} -> {new.version}", flush=True)
    if not changes and not binary_changes:
        statuses = [*(current.cargo_status(tool) for tool in plan.cargo), *(current.binary_status(tool) for tool in plan.binaries)]
        if failures := [status for status in statuses if not status.ok]:
            details = "; ".join(f"{status.name}: {status.actual}" for status in failures)
            raise ValueError(f"required managed tools failed verification: {details}; run toolchain sync to repair, then retry; no pins changed")
        print(
            "Declared Cargo tools and binaries are verified and current; no changes made."
            if statuses
            else "Skipped managed tool upgrades: no Cargo/prebuilt declarations."
        )
        return
    document = tomllib.loads(text)
    data = document["tool"]["research-repo-tools"] if source.name == "pyproject.toml" else document
    candidate = config.parse(data, root=settings.root)
    if dict(candidate.toolchain.cargo) != {tool.package: tool.version for tool in selected}:
        raise ValueError("candidate Cargo declarations do not match the selected versions")
    if dict(candidate.toolchain.binaries) != {tool.name: tool.version for tool in binaries}:
        raise ValueError("candidate binary declarations do not match the selected versions")
    if dry_run:
        print("Dry run: no installations or declaration changes.")
        return
    try:
        toolchain.Runtime(replace(plan, cargo=tuple(selected), binaries=tuple(binaries))).sync()
        files.replace_if_unchanged(source, original, text.encode("utf-8"))
    except (OSError, ValueError, RuntimeError) as error:
        raise RuntimeError(
            f"Cargo upgrade failed: {error}\n"
            "Cargo declarations were not published. Previous versioned tools remain available; "
            "successful candidate installations are retained. Fix the cause and rerun toolchain upgrade."
        ) from error
    print(f"Updated Cargo declarations in {source}", file=sys.stderr)
