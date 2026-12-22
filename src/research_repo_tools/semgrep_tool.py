"""Verify the selected Semgrep in the caller's shared Python environment."""

import json
import os
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from importlib.metadata import metadata
from importlib.resources import files
from pathlib import Path
from typing import Any

import yaml
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

from research_repo_tools import _python_probe, python_baseline, python_locks, release_credentials
from research_repo_tools._python_extras import requested_extras
from research_repo_tools._toml_strings import string_array
from research_repo_tools.config import Config
from research_repo_tools.process import ExecutableNotFoundError, resolve_executable, run_command_bytes, run_command_live
from research_repo_tools.toml_source import append_array_strings, set_value, uv_settings

__all__ = ["VerifiedScanner", "adopt_manifest", "command", "constraints", "validate", "verify"]

_PROBE_TIMEOUT_ENV = "RRT_SEMGREP_PROBE_TIMEOUT_SECONDS"
_MAX_PROBE_TIMEOUT = 300


def _probe_timeout() -> int:
    """Bound executable startup independently of interpreter, lock and scan timeouts."""
    value = os.environ.get(_PROBE_TIMEOUT_ENV, "30")
    if not (value.isascii() and value.isdecimal() and len(value) <= 3 and 1 <= int(value) <= _MAX_PROBE_TIMEOUT):
        raise RuntimeError(f"{_PROBE_TIMEOUT_ENV} must be a whole number of seconds from 1 to {_MAX_PROBE_TIMEOUT} (default 30)")
    return int(value)


def _supported_versions() -> SpecifierSet:
    requirements = [Requirement(raw) for raw in metadata(python_baseline.PACKAGE).get_all("Requires-Dist", [])]
    selected = [item for item in requirements if canonicalize_name(item.name) == "semgrep" and item.marker and item.marker.evaluate({"extra": "semgrep"})]
    if len(selected) != 1 or selected[0].url is not None or not selected[0].specifier:
        raise ValueError("installed semgrep extra must declare a scanner version requirement")
    return selected[0].specifier


def _requested(document: dict[str, Any]) -> bool:
    groups = python_baseline.package_groups(document)
    return any("semgrep" in requested_extras(item) for entries in groups.values() for item in entries)


@dataclass(frozen=True, slots=True)
class VerifiedScanner:
    """The Semgrep executable path and version established by scanner verification."""

    path: Path
    version: str


def _environment() -> dict[str, str]:
    """Keep the project environment, withholding credentials and Python injection."""
    # Coverage belongs to our wrapper, not the external scanner's worker pool.
    # Pool shutdown can interrupt coverage SQLite writes in those workers.
    env = {
        key: value
        for key, value in release_credentials.environment().items()
        if not key.upper().startswith(("PYTHON", "COVERAGE_")) and key.upper() != "__PYVENV_LAUNCHER__"
    }
    env.update(PYTHONNOUSERSITE="1", PYTHONSAFEPATH="1", PYTHONUTF8="1", SEMGREP_SEND_METRICS="off", OTEL_SDK_DISABLED="true")
    return env


def constraints() -> tuple[str, ...]:
    """Published Semgrep dependency overrides, shared with uv adoption."""
    text = files("research_repo_tools").joinpath("templates/semgrep-constraints.txt").read_text(encoding="utf-8")
    return tuple(line for line in text.splitlines() if line and not line.startswith("#"))


def command(binary: Path) -> tuple[str, ...]:
    """Return the native scanner's argument vector."""
    return (str(binary),)


def _scanner_environment(binary: Path, temporary: Path) -> dict[str, str]:
    env = _environment()
    # The native frontend can delegate to pysemgrep by name.
    env.update(
        PATH=os.pathsep.join((str(binary.parent), env.get("PATH", os.defpath))),
        SEMGREP_SETTINGS_FILE=str(temporary / "settings.yml"),
        SEMGREP_VERSION_CACHE_PATH=str(temporary / "version-cache"),
        SEMGREP_LOG_FILE=str(temporary / "semgrep.log"),
    )
    return env


def validate(settings: Config) -> int:
    """Stream native rule validation diagnostics and return the scanner's status."""
    section = settings.semgrep
    rules = settings.path(section.config) if section.config is not None else None
    if rules is None and not section.shared_rules:
        raise ValueError("Semgrep validation requires semgrep.config or semgrep.shared-rules")
    if rules is not None and not rules.is_file():
        raise ValueError(f"Semgrep configuration must be a regular file: {rules}")
    binary = verify(settings.root).path
    with tempfile.TemporaryDirectory(prefix="research-semgrep-validate-") as directory:
        configs = ["--config", str(rules)] if rules is not None else []
        if section.shared_rules:
            from research_repo_tools.semgrep import configured_rules

            selected = configured_rules(settings)
            shared = Path(directory) / "github-actions.yaml"
            shared.write_text(yaml.safe_dump({"rules": [selected[name] for name in section.shared_rules]}, sort_keys=False), encoding="utf-8", newline="\n")
            configs.extend(["--config", str(shared)])
        return run_command_live(
            binary,
            ["scan", "--validate", "--metrics", "off", "--disable-version-check", *configs],
            cwd=settings.root,
            env=_scanner_environment(binary, Path(directory)),
            timeout=settings.semgrep.timeout,
            check=False,
        ).returncode


def adopt_manifest(text: str) -> str:
    """Add the shared override for consumers requesting the Semgrep extra.

    Existing conflicting compatibility overrides require a deliberate consumer decision.
    Other overrides retain their original values and order.
    """
    document = tomllib.loads(text)
    if not _requested(document):
        return text
    uv = uv_settings(document)
    existing = uv.get("override-dependencies", [])
    if not isinstance(existing, list) or any(not isinstance(item, str) for item in existing):
        raise ValueError("tool.uv.override-dependencies must be requirement strings")
    wanted = [Requirement(raw) for raw in constraints()]
    present = [Requirement(raw) for raw in existing]
    for raw, item in zip(existing, present, strict=True):
        for required in wanted:
            if canonicalize_name(item.name) == canonicalize_name(required.name) and item != required:
                raise ValueError(f"{raw} conflicts with the shared Semgrep override {required}; reconcile before adoption")
    missing = [str(item) for item in wanted if item not in present]
    if not missing:
        return text
    if "override-dependencies" in uv:
        return append_array_strings(text, "tool.uv", "override-dependencies", missing)
    return set_value(text, "tool.uv", "override-dependencies", string_array(missing))


def _check_lock(root: Path, interpreter: Path, selected: Version, markers: dict[str, str], env: dict[str, str], uv: str | Path) -> None:
    manifest, lock = root / "pyproject.toml", root / "uv.lock"
    if not manifest.exists() and not lock.exists():
        return
    if not manifest.is_file() or not lock.is_file():
        raise ValueError("managed Semgrep requires both pyproject.toml and uv.lock")
    manifest_bytes, lock_bytes = manifest.read_bytes(), lock.read_bytes()
    selector = root / ".python-version"
    if selector.is_file():
        request = selector.read_text(encoding="utf-8").strip()
        expected = SpecifierSet(f"=={request}.*" if request.count(".") == 1 else f"=={request}")
        if not expected.contains(markers["python_full_version"], prereleases=True):
            raise ValueError(f"scanner interpreter does not match .python-version ({request})")
    lock_env = {key: value for key, value in env.items() if key.upper() not in _UV_REDIRECTS}
    run_command_bytes(
        uv,
        ["lock", "--check", "--offline", "--no-python-downloads", "--project", str(root), "--python", str(interpreter)],
        cwd=root,
        env=lock_env,
        timeout=30,
    )
    if manifest.read_bytes() != manifest_bytes or lock.read_bytes() != lock_bytes:
        raise ValueError("pyproject.toml or uv.lock changed while verifying Semgrep")
    locked = python_locks.active_versions(lock_bytes, "semgrep", markers)
    if locked != {selected}:
        expected = ", ".join(map(str, sorted(locked))) or "no scanner"
        raise ValueError(f"uv.lock selects {expected} for this interpreter; installed Semgrep is {selected}")


_UV_REDIRECTS = frozenset(
    {
        "UV_CONFIG_FILE",
        "UV_CONSTRAINT",
        "UV_ENV_FILE",
        "UV_LOCKED",
        "UV_FROZEN",
        "UV_OVERRIDE",
        "UV_PROJECT",
        "UV_PROJECT_ENVIRONMENT",
        "UV_PYTHON",
        "UV_WORKING_DIR",
        "UV_WORKING_DIRECTORY",
        "VIRTUAL_ENV",
    }
)


def _executable_version(binary: Path, root: Path, timeout: int) -> str:
    args = ["--disable-version-check", "--version"]
    with tempfile.TemporaryDirectory(prefix="research-semgrep-tool-") as directory:
        try:
            result = run_command_bytes(binary, args, cwd=root, env=_scanner_environment(binary, Path(directory)), timeout=timeout)
        except subprocess.TimeoutExpired as error:
            if timeout < _MAX_PROBE_TIMEOUT:
                advice = f"For slow startup, increase {_PROBE_TIMEOUT_ENV} up to {_MAX_PROBE_TIMEOUT} seconds and retry."
            else:
                advice = f"{_PROBE_TIMEOUT_ENV} is at its maximum. Check for slow startup and retry when the host is less busy."
            raise RuntimeError(f"Semgrep scanner verification failed: version probe timeout. {advice}\n{release_credentials.diagnostics(error)}") from error
    return result.stdout.decode("utf-8").strip()


def verify(root: Path, *, python: Path | None = None, uv: str | Path = "uv") -> VerifiedScanner:
    """Verify Semgrep in the selected interpreter.

    Never resolve/install dependencies or select a scanner-specific interpreter.
    Consumers request research-repo-tools[semgrep] in their locked dev graph.
    Absolute script discovery ignores unrelated ambient Semgrep executables.
    RRT_SEMGREP_PROBE_TIMEOUT_SECONDS sets the executable version probe's
    deadline only (1–300 whole seconds, default 30). Invalid settings,
    timeouts and failed verification raise RuntimeError.
    """
    timeout = _probe_timeout()
    root = root.absolute()
    env = _environment()
    try:
        interpreter = resolve_executable(python or Path(sys.executable), cwd=root, env=env)
        result = run_command_bytes(interpreter, _python_probe.command("semgrep-metadata"), cwd=root, env=env, timeout=30)
        data = json.loads(result.stdout)
        if isinstance(data, dict) and isinstance(data.get("error"), str):
            raise ValueError(data["error"])
        baseline = python_baseline.DEVELOPMENT_PYTHON
        markers = data.get("markers") if isinstance(data, dict) else None
        if not isinstance(markers, dict) or markers.get("python_version") != baseline or not isinstance(markers.get("python_full_version"), str):
            raise ValueError(f"Semgrep must use shared Python {baseline}")
        installed = data.get("version")
        if not isinstance(installed, str):
            raise ValueError("the shared environment did not return a Semgrep distribution version")
        selected = Version(installed)
        supported = _supported_versions()
        if selected.is_prerelease or not supported.contains(selected):
            raise ValueError(f"installed Semgrep {installed} is outside the supported stable range {supported}")
        _check_lock(root, interpreter, selected, markers, env, uv)
        path = data.get("path")
        if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_file():
            raise ValueError("the shared environment did not return an existing absolute Semgrep executable")
        binary = resolve_executable(Path(path), cwd=root, env=env).resolve()
        observed = _executable_version(binary, root, timeout)
        if observed != installed:
            raise ValueError(f"expected Semgrep {installed}, executable reported {observed[:200]!r}")
        return VerifiedScanner(binary, installed)
    except (ExecutableNotFoundError, OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"Semgrep scanner verification failed: {release_credentials.diagnostics(error)}") from error
    except ValueError as error:
        raise RuntimeError(
            f"Semgrep scanner verification failed: {release_credentials.diagnostics(error)}; "
            "request research-repo-tools[semgrep], adopt its shared override, and sync the locked dev environment"
        ) from error
