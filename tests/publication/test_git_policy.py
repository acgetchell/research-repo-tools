"""The standalone consumer suite honors the same Git policy as pytest fixtures."""

import subprocess
import sys
from pathlib import Path

import pytest

from tests.fixture_environment import pytest_environment


@pytest.mark.parametrize("setting", [None, "1"], ids=["default", "skip-git"])
def test_standalone_git_fixture_selection(setting: str | None, tmp_path: Path) -> None:
    # Check both collection and the actual skip without executing Git in the default case.
    script = """
import os, sys
import pytest
skip = sys.argv[2] == "skip-git"
assert os.environ.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == ("1" if skip else None)
class Observed:
    def pytest_collection_finish(self, session):
        assert len(session.items) == 2
        for item in session.items:
            mark = item.get_closest_marker("skipif")
            assert mark is not None and bool(mark.args[0]) == skip
    def pytest_sessionfinish(self, session):
        if skip:
            reporter = session.config.pluginmanager.get_plugin("terminalreporter")
            assert len(reporter.stats.get("skipped", [])) == 2
args = [sys.argv[1] + "::TestGitPublicationConsumer", "--disable-plugin-autoload", "-p", "no:cacheprovider"]
if not skip:
    args.append("--collect-only")
import subprocess
real_run = subprocess.run
def checked_run(command, *args, **kwargs):
    from pathlib import Path
    if isinstance(command, (list, tuple)) and Path(command[0]).stem.lower() == "git":
        raise AssertionError("Git fixture executed")
    return real_run(command, *args, **kwargs)
with pytest.MonkeyPatch.context() as scope:
    scope.setattr(subprocess, "run", checked_run)
    raise SystemExit(pytest.main(args, plugins=[Observed()]))
"""
    suite = Path(__file__).with_name("public_publication_consumer.py")
    environment = pytest_environment()
    environment.pop("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS", None)
    if setting is not None:
        environment["RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS"] = setting
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, str(suite), "skip-git" if setting == "1" else "default"],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
