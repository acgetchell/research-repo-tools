"""Audit locked third-party requirements without treating this checkout as a release."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from research_repo_tools._diagnostics import redact_credentials
from research_repo_tools.process import ExecutableNotFoundError, format_exception_diagnostics, run_safe_command

ROOT = Path(__file__).resolve().parents[1]


def _active_pins(requirements: Path) -> set[tuple[str, Version]]:
    """Read the exact registry pins applicable to this host from uv's hashed export."""
    pins = set()
    for raw in requirements.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "--hash=")):
            continue
        requirement = Requirement(line.removesuffix("\\").partition(" --hash=")[0].strip())
        if requirement.marker is not None and not requirement.marker.evaluate():
            continue
        match tuple(requirement.specifier):
            case [specifier] if specifier.operator == "==":
                pins.add((canonicalize_name(requirement.name), Version(specifier.version)))
            case _:
                raise ValueError(f"uv exported an unpinned dependency: {requirement.name}")
    if not pins:
        raise ValueError("uv exported no third-party requirements to audit on this host")
    return pins


def _findings(report: Path, expected: set[tuple[str, Version]]) -> list[tuple[str, str, str]]:
    """Require one completed audit for every selected package, including clean ones."""
    packages = json.loads(report.read_bytes())["dependencies"]
    if not isinstance(packages, list):
        raise ValueError("expected a dependency list")
    audited = set()
    findings = []
    for package in packages:
        name, version, vulnerabilities = package["name"], package["version"], package["vulns"]
        if not isinstance(name, str) or not isinstance(version, str) or not isinstance(vulnerabilities, list):
            raise ValueError("invalid package record")
        key = (canonicalize_name(name, validate=True), Version(version))
        if key in audited:
            raise ValueError(f"duplicate package record for {name}")
        audited.add(key)
        for item in vulnerabilities:
            advisory = item["id"]
            if not isinstance(advisory, str) or not advisory.strip():
                raise ValueError(f"missing advisory identifier for {name}")
            findings.append((name, version, advisory))
    if audited != expected:
        differences = []
        for label, pins in (("missing", expected - audited), ("unexpected", audited - expected)):
            if pins:
                differences.append(f"{label}: " + ", ".join(f"{name}=={version}" for name, version in sorted(pins)))
        raise ValueError("audited packages differ from the host's exported requirements: " + "; ".join(differences))
    return findings


def main() -> int:
    """Audit the locked dependencies in a disposable directory and return the audit status."""
    with tempfile.TemporaryDirectory(prefix="research-repo-tools-audit-") as directory:
        requirements = Path(directory) / "requirements.txt"
        run_safe_command(
            "uv",
            [
                "export",
                "--project",
                str(ROOT),
                "--locked",
                "--all-groups",
                "--all-extras",
                "--no-emit-project",
                "--format",
                "requirements-txt",
                "--output-file",
                str(requirements),
            ],
            cwd=ROOT,
            timeout=120,
        )
        expected = _active_pins(requirements)
        report = Path(directory) / "audit.json"
        result = run_safe_command(
            sys.executable,
            [
                "-m",
                "pip_audit",
                "--strict",
                "--format",
                "json",
                "--output",
                str(report),
                "--require-hashes",
                "--disable-pip",
                "--cache-dir",
                str(Path(directory) / "cache"),
                "--requirement",
                str(requirements),
            ],
            cwd=ROOT,
            timeout=300,
            check=False,
            capture_output=False,
        )
        if result.returncode not in (0, 1) or not report.is_file():
            print(f"Dependency advisory audit did not complete (exit {result.returncode}).", file=sys.stderr)
            return result.returncode if result.returncode not in (0, 1) else 2
        try:
            findings = _findings(report, expected)
            if bool(result.returncode) != bool(findings):
                raise ValueError("audit status disagrees with reported advisories")
        except (KeyError, TypeError, ValueError) as error:
            print(f"Incomplete dependency advisory report: {error}", file=sys.stderr)
            return 2
        for package, version, advisory in findings:
            print(f"Advisory finding: {package}=={version} {advisory}", file=sys.stderr)
        return result.returncode


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ExecutableNotFoundError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Dependency audit failed: {redact_credentials(format_exception_diagnostics(error))}", file=sys.stderr)
        raise SystemExit(2) from error
