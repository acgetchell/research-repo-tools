"""Dependency-audit failures retain the export tool's captured diagnostics."""

import json
import runpy
import subprocess
from pathlib import Path

import pytest

from research_repo_tools import process


@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(
            2, ["uv", "export"], output=b"partial export", stderr=b"lockfile is stale https://example.invalid/index?token=fixture-private"
        ),
        subprocess.TimeoutExpired(["uv", "export"], 120, output=b"partial export", stderr=b"still resolving"),
    ],
)
def test_export_failure_preserves_diagnostics(error, monkeypatch, capsys) -> None:
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(process, "run_safe_command", fail)
    with pytest.raises(SystemExit) as caught:
        runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/audit_dependencies.py"), run_name="__main__")
    assert caught.value.code == 2
    output = capsys.readouterr()
    assert not output.out
    assert "partial export" in output.err
    assert error.stderr.decode().split(" https:")[0] in output.err
    assert "fixture-private" not in output.err


@pytest.mark.parametrize(
    "requirements, export_error",
    [
        ("# generated\n", "no third-party requirements"),
        ("pinned==1\noptional-fixture>=1\n", "uv exported an unpinned dependency: optional-fixture"),
        ("optional-fixture==1.0 --hash=sha256:" + "a" * 64 + "\n", None),
    ],
)
def test_audit_handoff_requires_nonempty_locked_export_including_extras(requirements, export_error, monkeypatch, capsys):
    """Pass the actual exported inventory to the auditor and preserve its failure status."""
    audits = []

    def run(program, args, **kwargs):
        if program == "uv":
            assert {"--locked", "--all-extras", "--all-groups", "--no-emit-project"} <= set(args)
            Path(args[args.index("--output-file") + 1]).write_bytes(requirements.encode())
            return subprocess.CompletedProcess(args, 0)
        assert "--require-hashes" in args
        audits.append(Path(args[args.index("--requirement") + 1]).read_bytes())
        return subprocess.CompletedProcess(args, 9)

    monkeypatch.setattr(process, "run_safe_command", run)
    with pytest.raises(SystemExit) as caught:
        runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/audit_dependencies.py"), run_name="__main__")
    if export_error is not None:
        assert caught.value.code == 2 and not audits
        assert export_error in capsys.readouterr().err
    else:
        assert caught.value.code == 9 and audits == [requirements.encode()]


@pytest.mark.parametrize(
    "packages, status, expected",
    [
        (None, 1, 2),
        ({}, 0, 2),
        ([{"name": "sample", "version": "1", "vulns": []}], 1, 2),
        ([{"name": "sample", "version": "1", "vulns": []}], 0, 0),
        (b'[{"name":"sample","version":"1","vulns":[{"id":"GHSA-example"}],"vulns":[]}]', 0, 2),
        ([{"name": "sample", "version": "1", "skip_reason": "unavailable", "vulns": []}], 0, 2),
        ([{"name": "sample", "version": "1", "vulns": []}, {"name": "Sample", "version": "1.0", "vulns": []}], 0, 2),
        ([{"name": "sample", "version": "1", "vulns": [{"id": " "}]}], 1, 2),
        ([{"name": "sample", "version": "1", "vulns": [{"id": "GHSA-example"}]}], 1, 1),
        ([{"name": "sample", "version": "1", "vulns": [{"id": "GHSA-example"}]}], 0, 2),
        ([{"vulns": []}], 0, 2),
        ([], 0, 2),
        ([{"name": "sample", "version": "2", "vulns": []}], 0, 2),
        ([{"name": "sample", "version": "1", "vulns": {}}], 0, 2),
    ],
)
def test_audit_separates_findings_from_service_failure(packages, status, expected, monkeypatch, capsys):
    def run(program, args, **kwargs):
        if program == "uv":
            Path(args[args.index("--output-file") + 1]).write_bytes(b'sample==1\nother==1 ; python_version < "2"\n')
            return subprocess.CompletedProcess(args, 0)
        if packages is not None:
            records = packages if isinstance(packages, bytes) else json.dumps(packages).encode()
            Path(args[args.index("--output") + 1]).write_bytes(b'{"dependencies":' + records + b"}")
        return subprocess.CompletedProcess(args, status)

    monkeypatch.setattr(process, "run_safe_command", run)
    with pytest.raises(SystemExit) as caught:
        runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/audit_dependencies.py"), run_name="__main__")
    assert caught.value.code == expected
    diagnostic = capsys.readouterr().err
    assert ("Advisory finding: sample==1 GHSA-example" in diagnostic) == (expected == 1)
    if packages == [{"name": "sample", "version": "2", "vulns": []}]:
        assert "missing: sample==1" in diagnostic
        assert "unexpected: sample==2" in diagnostic
