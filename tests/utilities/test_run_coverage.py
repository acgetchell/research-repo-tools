"""Exercise the maintainer's coverage merge with real workers and child data."""

import os
import runpy
import shutil
import subprocess
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from coverage import Coverage, CoverageData

from research_repo_tools import files
from tests.fixtures import FIXTURES, load_script

RUNNER = Path(__file__).resolve().parents[2] / "scripts/run_coverage.py"


def test_coverage_controller_in_isolation(isolated_pytest, monkeypatch):
    # Starting Coverage in this worker would disable its own automatic coverage.
    for key in tuple(os.environ):
        if key.upper().startswith("COVERAGE_"):
            monkeypatch.delenv(key)
    isolated_pytest(TestController, expected=5)


def isolated_child():
    """Run the application from a worker, leaving a shard and a selectable test status."""
    Path(os.environ["COVERAGE_FILE"] + ".interrupted").touch()
    subprocess.run([sys.executable, "application.py"], check=True)
    if os.environ["RRT_TEST_WORKER_STATUS"] == "1":
        assert False


class TestController:
    def isolated_project_coverage_measures_owned_roots_without_generated_cache_inventory(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        policy = tomllib.loads((RUNNER.parents[1] / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["coverage"]["run"]
        names = ("src/research_repo_tools/owned.py", "scripts/owned.py", "target/review-uv-cache/unrelated.py")
        for name in names:
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(FIXTURES / "consumer_application.py", path)
        coverage = Coverage(config_file=False, source=policy["source"], omit=policy["omit"])
        with coverage.collect():
            for name in names:
                runpy.run_path(name)
        assert sorted(Path(name).relative_to(tmp_path).as_posix() for name in coverage.get_data().measured_files()) == [
            "scripts/owned.py",
            "src/research_repo_tools/owned.py",
        ]
        assert capsys.readouterr() == ("", "")

    @pytest.mark.parametrize("damage", [b"not a coverage database\n", b"SQLite format 3\0" + b"\0" * 100])
    @pytest.mark.parametrize("block_rename", [False, True], ids=["native", "sharing-violation-model"])
    def isolated_corrupt_shard_preserves_prior_report_and_all_raw_measurements(self, tmp_path, damage, block_rename, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_bytes(b'[tool.coverage.run]\nsource=["."]\n')
        source = tmp_path / "application.py"
        shutil.copyfile(FIXTURES / "consumer_application.py", source)
        report = tmp_path / "coverage" / "cobertura.xml"
        report.parent.mkdir()
        database = tmp_path / ".coverage"
        before = {database: b"previous database", report: b"previous report"}
        for path, payload in before.items():
            path.write_bytes(payload)
        valid = tmp_path / "complete.sqlite"
        data = CoverageData(str(valid))
        data.add_lines({str(source): {1}})
        data.write()
        raw = {".coverage.a-complete": valid.read_bytes(), ".coverage.z-broken": damage}
        rename = os.rename

        def rename_without_open_shards(source, destination, *args, **kwargs):
            if (Path(source) / ".coverage.z-broken").is_file():
                raise PermissionError("injected Windows sharing violation")
            return rename(source, destination, *args, **kwargs)

        def completed_tests(args, *, env, **kwargs):
            for name, content in raw.items():
                (Path(env["COVERAGE_FILE"]).parent / name).write_bytes(content)
            return subprocess.CompletedProcess(args, 0)

        if block_rename:
            monkeypatch.setattr(os, "rename", rename_without_open_shards)
        monkeypatch.setattr(subprocess, "run", completed_tests)
        runner = runpy.run_path(str(RUNNER))
        with pytest.raises(RuntimeError, match="Incomplete coverage.*previous report preserved") as error:
            runner["main"]([])
        assert capsys.readouterr().out == ""
        assert {path: path.read_bytes() for path in before} == before
        (retained,) = report.parent.glob("failed-*")
        assert str(retained) in str(error.value)
        assert {name: (retained / name).read_bytes() for name in raw} == raw
        assert {path.name for path in retained.iterdir()} <= {*raw, ".coverage"}
        complete = CoverageData(str(retained / ".coverage.a-complete"), read_only=True)
        complete.read()
        assert complete.lines(str(source)) == [1]
        assert not list(report.parent.glob(".run-*"))


@pytest.mark.parametrize("failure", ["render", "publish"])
def test_failed_coverage_publication_preserves_previous_pair(tmp_path, monkeypatch, failure):
    harness = load_script(RUNNER)
    monkeypatch.chdir(tmp_path)
    database = tmp_path / ".coverage"
    report = tmp_path / "coverage" / "cobertura.xml"
    report.parent.mkdir()
    before = {database: b"previous database", report: b"previous report"}
    for path, payload in before.items():
        path.write_bytes(payload)

    class FakeCoverage:
        def __init__(self, *, data_file):
            self.data = Path(data_file)

        def combine(self, **kwargs):
            pass

        def save(self):
            self.data.write_bytes(b"new database")

        def report(self, **kwargs):
            pass

        def xml_report(self, *, outfile):
            Path(outfile).write_bytes(b"new report")
            if failure == "render":
                raise OSError("injected render failure")

    replace = files.os.replace

    def fail_report(source, destination):
        if Path(destination) == report and Path(source).read_bytes() == b"new report":
            raise OSError("injected publish failure")
        return replace(source, destination)

    monkeypatch.setattr(harness, "Coverage", FakeCoverage)
    monkeypatch.setattr(harness.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0))
    if failure == "publish":
        monkeypatch.setattr(files.os, "replace", fail_report)
    with pytest.raises(OSError, match=f"injected {failure} failure"):
        harness.main([])
    assert {path: path.read_bytes() for path in before} == before
    assert set(tmp_path.iterdir()) == {database, report.parent}
    assert list(report.parent.iterdir()) == [report]


@pytest.mark.parametrize(
    ("outcome", "exit_code"), [(KeyboardInterrupt(), 130), (-2, 130), (130, 130), (0xC000013A, 130), (-15, 143), (2, 2), (3, 3), (4, 4), (5, 5)]
)
def test_incomplete_coverage_preserves_worker_shards_and_prior_reports(tmp_path, monkeypatch, capsys, outcome, exit_code):
    """Preserve in-flight worker data and report why the child could not finish."""
    runner = runpy.run_path(str(RUNNER))["main"]
    monkeypatch.chdir(tmp_path)
    report = tmp_path / "coverage/cobertura.xml"
    report.parent.mkdir()
    database = tmp_path / ".coverage"
    report.write_bytes(b"previous report")
    database.write_bytes(b"previous database")

    def interrupt(args, *, env, **kwargs):
        Path(env["COVERAGE_FILE"] + ".worker").write_bytes(b"in progress")
        if isinstance(outcome, KeyboardInterrupt):
            raise outcome
        return subprocess.CompletedProcess(args, outcome)

    monkeypatch.setattr(subprocess, "run", interrupt)
    assert runner([]) == exit_code
    (retained,) = report.parent.glob("failed-*")
    assert (retained / ".coverage.worker").read_bytes() == b"in progress"
    assert str(retained) in capsys.readouterr().err
    assert report.read_bytes() == b"previous report"
    assert database.read_bytes() == b"previous database"


@pytest.mark.parametrize("test_status", [0, 1])
def test_coverage_keeps_child_branch_data_and_reports_test_status(tmp_path, test_status):
    (tmp_path / "pyproject.toml").write_bytes(
        b'[tool.coverage.run]\nsource=["."]\nomit=["test_*.py"]\nbranch=true\nrelative_files=true\npatch=["subprocess"]\n'
    )
    shutil.copyfile(FIXTURES / "consumer_application.py", tmp_path / "application.py")
    env = {key: value for key, value in os.environ.items() if not key.startswith(("COVERAGE_", "PYTEST_"))}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["RRT_TEST_WORKER_STATUS"] = str(test_status)
    # Nested workers must not rotate other pytest runs in the user's shared temp root.
    result = subprocess.run(
        [
            sys.executable,
            str(RUNNER),
            "-p",
            "xdist.plugin",
            "-n",
            "2",
            "--dist",
            "worksteal",
            "--basetemp",
            str(tmp_path / "pytest-workers"),
            "-o",
            "python_functions=isolated_*",
            f"{__file__}::isolated_child",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == test_status, result.stdout + result.stderr
    report = ET.parse(tmp_path / "coverage/cobertura.xml")
    assert report.find(".//class[@filename='application.py']/lines/line[@number='3'][@hits='1']") is not None
    branch = report.find(".//class[@filename='application.py']/lines/line[@number='2'][@branch='true']")
    assert branch is not None and branch.get("condition-coverage") == "50% (1/2)"
    if test_status:
        (retained,) = (tmp_path / "coverage").glob("failed-*")
        assert f"Pytest failed with exit status {test_status}" in result.stderr
        assert str(retained) in result.stderr
        diagnostics = ET.parse(retained / "pytest.xml")
        failure = diagnostics.find(".//testcase[@name='isolated_child']/failure")
        assert failure is not None and "assert False" in (failure.text or "")
        assert (retained / ".coverage").read_bytes() == (tmp_path / ".coverage").read_bytes()
        assert (retained / "cobertura.xml").read_bytes() == (tmp_path / "coverage/cobertura.xml").read_bytes()
        assert list(retained.glob(".coverage.*"))
    else:
        assert list((tmp_path / "coverage").iterdir()) == [tmp_path / "coverage" / "cobertura.xml"]
