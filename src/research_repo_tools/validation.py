"""Configured command checks and reusable executable/package preflights."""

import os
import platform
import re
import sys
import tempfile
import tomllib
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from research_repo_tools._parsed_values import positive_integer
from research_repo_tools.cargo_fingerprint import cargo_fingerprint
from research_repo_tools.evidence import _load_json, _object, _string, deterministic_json, fingerprint_files, sha256
from research_repo_tools.files import _validate_distinct_paths, replace_many
from research_repo_tools.measurement import _strings, resolve_revision
from research_repo_tools.process import resolve_executable, run_command
from research_repo_tools.publication import _inventory, _path
from research_repo_tools.publication_config import _table

__all__ = ["check_cargo_metadata", "check_cargo_package", "require_executables", "run_checks"]

_RELEASE_TEST_RECEIPTS = {stage: f"target/rrt-release-tests/{stage}.json" for stage in ("ordinary", "slow")}


def require_executables(root: Path, names: tuple[str, ...]) -> tuple[Path, ...]:
    """Resolve every prerequisite without installing or launching any of them."""
    return tuple(resolve_executable(name, cwd=root) for name in names)


def run_checks(root: Path, configuration: str, names: tuple[str, ...] = ()) -> None:
    """Run named checks from trusted schema-1 TOML and require literal markers.

    The consumer owns commands, execution order and scientific output markers.
    Parse all selected commands before any execution. Capture each command's
    stdout/stderr with a deadline; echo them and fail on a nonzero status or
    absent marker. Explicit binary paths use platform executable discovery.
    """
    _, prerequisites, checks = _read_checks(_path(root.resolve(), configuration).read_bytes())
    _run_selected(root, prerequisites, checks, names)


def _read_checks(declaration: bytes):
    raw = _table(tomllib.loads(declaration.decode("utf-8")), "validation", {"schema", "checks"}, {"prerequisites", "release-tests"})
    if type(raw["schema"]) is not int or raw["schema"] != 1:
        raise ValueError("validation schema must be integer 1")
    if not isinstance(raw["checks"], list) or not raw["checks"]:
        raise ValueError("validation checks must be a nonempty array")
    checks = []
    for entry in raw["checks"]:
        check = _table(entry, "validation check", {"name", "command"}, {"expect", "timeout"})
        name = _string(check["name"], "check name")
        command = _strings(check["command"], "check command")
        expected = _strings(check.get("expect", []), "expected markers", nonempty=False)
        timeout = positive_integer(check.get("timeout", 300), "check timeout")
        checks.append((name, command, expected, timeout))
    if len({check[0] for check in checks}) != len(checks):
        raise ValueError("validation check names must be unique and select known entries")
    prerequisites = _strings(raw.get("prerequisites", []), "prerequisites", nonempty=False)
    return raw, prerequisites, checks


def _run_selected(root, prerequisites, checks, names):
    available = {check[0] for check in checks}
    if len(set(names)) != len(names) or set(names) - available:
        raise ValueError("validation check names must be unique and select known entries")
    require_executables(root, prerequisites)
    for name, command, expected, timeout in checks:
        if names and name not in names:
            continue
        result = run_command(command[0], command[1:], cwd=root, timeout=timeout)
        print(result.stdout, end="")
        print(result.stderr, end="", file=sys.stderr)
        for marker in expected:
            if marker not in result.stdout:
                raise ValueError(f"check {name} is missing expected output marker {marker!r}")


def _release_test_policy(raw: dict[str, object]) -> dict[str, object]:
    return _table(raw.get("release-tests"), "release-tests", {"ordinary", "slow", "inputs", "probes"}, {"environment"})


def check_release_test_outputs(root: Path, configuration: str, outputs: tuple[Path, ...], *, checkpoint_entries: tuple[Path, ...] = ()) -> bytes:
    """Check release writes against protected paths and return the declaration that selected them."""
    declaration = _path(root, configuration).read_bytes()
    raw, _, _ = _read_checks(declaration)
    patterns = _strings(_release_test_policy(raw)["inputs"], "correctness inputs")
    protected = dict.fromkeys((configuration, *_RELEASE_TEST_RECEIPTS.values(), *_inventory(root, patterns)))
    _validate_distinct_paths((*outputs, *(_path(root, name) for name in protected)))
    # The checkpoint directory in outputs already protects existing inputs beneath it.
    # Its future journal entries can also enter the inventory through a glob.
    for path in (*outputs, *checkpoint_entries):
        name = PurePosixPath(path.relative_to(root).as_posix())
        if any(name.full_match(pattern, case_sensitive=False) for pattern in patterns):
            raise ValueError(f"release output matches a correctness input pattern: {name}")
    return declaration


def release_tests(root: Path, configuration: str, stage: str, *, reuse: bool = True) -> Callable[[], None]:
    """Run or reuse the selected suites and return a verifier for their tested inputs."""
    verify, _ = _passed_release_tests(root, configuration, stage, reuse=reuse)
    return verify


def _correctness_observer(root: Path, configuration: str, declaration: bytes, policy: dict[str, object]) -> Callable[[], dict[str, object]]:
    """Capture the identity used by both acquisition and offline promotion."""
    inputs = _strings(policy["inputs"], "correctness inputs")
    # A future receipt can match a glob even before the first run creates it.
    if any(PurePosixPath(name).full_match(pattern, case_sensitive=False) for name in _RELEASE_TEST_RECEIPTS.values() for pattern in inputs):
        raise ValueError("correctness inputs must exclude the release-test receipt paths")
    variables = _strings(policy.get("environment", []), "correctness environment", nonempty=False)
    if not isinstance(policy["probes"], list) or not policy["probes"]:
        raise ValueError("release-tests requires version probes for the selected toolchain")
    probes = [_strings(command, "tool version probe") for command in policy["probes"]]

    def identity() -> dict[str, object]:
        if _path(root, configuration).read_bytes() != declaration:
            raise ValueError("correctness declaration changed during validation")
        files = _inventory(root, inputs)
        _validate_distinct_paths((*(root / name for name in _RELEASE_TEST_RECEIPTS.values()), *(root / name for name in files)))
        versions = [run_command(cmd[0], cmd[1:], cwd=root, timeout=30) for cmd in probes]
        if any(not (v.stdout + v.stderr).strip() for v in versions):
            raise ValueError("tool version probe returned no output")
        observed = {
            "schema": "research-repo-tools/release-tests/v2",
            "revision": resolve_revision(root, "HEAD"),
            "configuration": sha256(declaration),
            "inputs": fingerprint_files(root, tuple(map(Path, files))),
            "execute_bits": [(name, bits) for name in files if os.name != "nt" and (bits := (root / name).stat().st_mode & 0o111)],
            "platform": [sys.platform, platform.machine()],
            "environment": sha256(deterministic_json({key: os.environ.get(key) for key in variables})),
            "tools": [[p, v.stdout, v.stderr] for p, v in zip(probes, versions, strict=True)],
        }
        # Cargo can select a different test profile outside the declared source
        # tree. Bind reuse and offline promotion to the same build inputs.
        manifest = root / "Cargo.toml"
        if "Cargo.toml" in files or any(name.casefold() == "cargo.toml" and manifest.is_file() and manifest.samefile(root / name) for name in files):
            observed["cargo_build"] = cargo_fingerprint(root)
        if _path(root, configuration).read_bytes() != declaration:
            raise ValueError("correctness declaration changed during validation")
        if _inventory(root, inputs) != files:
            raise ValueError("correctness input inventory changed during validation")
        return observed

    return identity


def verify_acquired_correctness(root: Path, configuration: str, expected: str) -> None:
    """Reject stale evidence without running any correctness suites or measurements."""
    declaration = _path(root, configuration).read_bytes()
    raw, _, _ = _read_checks(declaration)
    observe = _correctness_observer(root, configuration, declaration, _release_test_policy(raw))
    if _passed_identity(observe(), "slow") != expected:
        raise ValueError("retained measurements do not match the current release correctness inputs")


def _passed_identity(candidate: dict[str, object], stage: str) -> str:
    return sha256(deterministic_json({**candidate, "passed-through": stage}))


def _passed_release_tests(root: Path, configuration: str, stage: str, *, reuse: bool = True) -> tuple[Callable[[], None], str]:
    """Return a freshness check and the identity of the checks passed before acquisition."""
    from research_repo_tools.performance_release import _scratch

    root = root.resolve(strict=True)
    if stage not in ("ordinary", "slow"):
        raise ValueError("select ordinary or slow release tests")
    config_path = _path(root, configuration)
    receipts = {suite: _scratch(root, name) for suite, name in _RELEASE_TEST_RECEIPTS.items()}
    _validate_distinct_paths((config_path, *receipts.values()))
    declaration = config_path.read_bytes()
    raw, prerequisites, checks = _read_checks(declaration)
    policy = _release_test_policy(raw)
    suites = {name: _strings(policy[name], name) for name in ("ordinary", "slow")}
    inventory = (*suites["ordinary"], *suites["slow"])
    if len(set(inventory)) != len(inventory) or sorted(inventory) != sorted(check[0] for check in checks):
        raise ValueError("ordinary and slow must partition the declared correctness checks exactly once")
    identity = _correctness_observer(root, configuration, declaration, policy)
    for suite, receipt in receipts.items():
        if receipt.exists():
            prior = _object(_load_json(receipt.read_bytes(), str(receipt)), "release-test receipt")
            if prior.get("schema") not in ("research-repo-tools/release-tests/v1", "research-repo-tools/release-tests/v2") or prior.get("suite") != suite:
                raise ValueError(f"release-test receipt path contains unrelated data: {receipt}")

    candidate = identity()

    def verify() -> None:
        if identity() != candidate:
            raise ValueError("correctness inputs changed since release validation")

    for suite in suites:
        receipt = receipts[suite]
        expected = deterministic_json({**candidate, "suite": suite, "checks": [check for check in checks if check[0] in suites[suite]]})
        if (reuse or suite != stage) and receipt.exists() and receipt.read_bytes() == expected:
            print(f"Reusing passed {suite} checks for the prepared source.")
        else:
            receipt.unlink(missing_ok=True)
            print(f"Running {suite} checks: {', '.join(suites[suite])}", flush=True)
            _run_selected(root, prerequisites, checks, suites[suite])
            replace_many({receipt: expected}, verify=verify)
        if suite == stage:
            break
    verify()
    return verify, _passed_identity(candidate, stage)


def check_cargo_metadata(root: Path, *, package: str | None = None) -> None:
    """Check keyword/category/description constraints before native packaging."""
    _cargo_metadata(root, package)


def _cargo_metadata(root: Path, package: str | None) -> dict[str, object]:
    data = _object(
        _load_json(run_command("cargo", ["metadata", "--locked", "--no-deps", "--format-version=1"], cwd=root).stdout.encode(), "Cargo metadata"),
        "Cargo metadata",
    )
    packages = data.get("packages")
    if not isinstance(packages, list):
        raise ValueError("Cargo metadata packages must be an array")
    entries = [_object(item, "Cargo package") for item in packages]
    if package is not None:
        entries = [item for item in entries if item.get("name") == package]
    if len(entries) != 1:
        raise ValueError("select exactly one Cargo package for metadata validation")
    selected = entries[0]
    keywords = _strings(selected.get("keywords"), "Cargo keywords", nonempty=False)
    if len(keywords) > 5 or any(len(value) > 20 or re.fullmatch(r"[A-Za-z0-9_-]+", value) is None for value in keywords):
        raise ValueError("Cargo keywords require at most five ASCII alphanumeric/underscore/hyphen strings of at most 20 characters")
    categories = _strings(selected.get("categories"), "Cargo categories", nonempty=False)
    if len(categories) > 5:
        raise ValueError("Cargo categories require at most five entries")
    description = _string(selected.get("description"), "Cargo description")
    if len(description) > 1000:
        raise ValueError("Cargo description exceeds 1000 characters")
    return selected


def check_cargo_package(root: Path, package: str, *, output: Path | None = None) -> None:
    """Verify default and all-feature Cargo publish dry runs, optionally retaining their common bytes."""
    from research_repo_tools.archives import ArchiveLimits
    from research_repo_tools.release_assets import _asset_name
    from research_repo_tools.release_evidence import _bounded_file
    from research_repo_tools.release_interfaces import write_release_outputs

    metadata = _cargo_metadata(root, package)
    name = _asset_name(f"{package}-{_string(metadata.get('version'), 'Cargo version')}.crate")
    limit = ArchiveLimits().archive_bytes
    retained = None
    with tempfile.TemporaryDirectory(prefix="rrt-cargo-package-") as temporary:
        for phase, features in (("default", []), ("all", ["--all-features"])):
            target = Path(temporary).resolve() / phase
            run_command(
                "cargo",
                ["publish", "--locked", "--dry-run", "--registry", "crates-io", "--package", package, "--target-dir", str(target), *features],
                cwd=root,
                env={**os.environ, "CARGO_BUILD_BUILD_DIR": str(target)},
                timeout=3600,
            )
            for subdirectory in ("tmp-crate", "tmp-registry"):
                archive = target / "package" / subdirectory / name
                if archive.resolve(strict=True) != archive:
                    raise ValueError(f"Cargo archive path contains a link: {archive}")
                data = _bounded_file(archive, limit)
                if retained is not None and data != retained:
                    raise ValueError(f"Cargo publish dry runs produced inconsistent archive bytes: {phase}/{subdirectory}/{name}")
                retained = data
    if output is not None:
        write_release_outputs(output / name, retained)
