"""Shared controls for pinned tools and disposable Git test fixtures."""

import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from pathlib import Path
from subprocess import DEVNULL, CompletedProcess
from subprocess import run as run_subprocess
from types import FunctionType

import pytest

from tests.doubles import temporary_mapping
from tests.fixture_environment import cargo_environment, git_environment, git_mutations_disabled, rust_channel, workflow_bash


@pytest.fixture
def isolated_command(request, tmp_path_factory):
    """Select one isolated_* check with private pytest scratch space."""

    def command(check: FunctionType | type, *python_args: str, path: Path = request.path):
        python = [sys.executable, "-I", "-B", "-X", "utf8", *python_args]
        runner = ["-m", "pytest", "--disable-plugin-autoload", "-p", "no:cacheprovider", "-o", "python_functions=isolated_*"]
        return [*python, *runner, "--basetemp", tmp_path_factory.mktemp("workers"), f"{path}::{check.__name__}"]

    return command


@pytest.fixture
def isolated_pytest(request, tmp_path, isolated_command):
    """Run only the selected isolated_* check in a fresh interpreter."""
    from tests.fixture_environment import pytest_environment

    def run(
        check: FunctionType | type,
        *python_args: str,
        path: Path = request.path,
        expected: int = 1,
        cwd: Path = tmp_path,
        env: Mapping[str, str] | None = None,
        timeout: int = 30,
    ) -> None:
        result = run_subprocess(
            [*isolated_command(check, *python_args, path=path), "-q", "--color=no"],
            cwd=cwd,
            env={**pytest_environment(), **(env or {})},
            capture_output=True,
            encoding="utf-8",
            timeout=timeout,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert pytest.RunResult.parse_summary_nouns(result.stdout.splitlines()).get("passed") == expected, result.stdout

    return run


@pytest.fixture(scope="session", autouse=True)
def pinned_rust_toolchain() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("RUSTUP_TOOLCHAIN", rust_channel())
        yield


@pytest.fixture
def cargo_project(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Run a native consumer under the pinned toolchain with a private Cargo home."""
    area = tmp_path_factory.mktemp("cargo")
    project = area / "consumer café"
    project.mkdir()
    with temporary_mapping(os.environ, cargo_environment(area / "cargo-home"), clear=True):
        yield project


@pytest.fixture
def git_mutations_allowed(isolated_git_environment: None) -> None:
    if git_mutations_disabled():
        pytest.skip("Git mutations disabled by RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS=1")


@pytest.fixture
def isolated_git_environment(resources: ExitStack) -> None:
    """Restore nested overrides in the same order as the rest of the fixture."""
    resources.enter_context(temporary_mapping(os.environ, git_environment(), clear=True))


@pytest.fixture
def resources() -> Iterator[ExitStack]:
    """Release test-owned contexts and callbacks even when setup fails."""
    with ExitStack() as stack:
        yield stack


@pytest.fixture
def launched_processes(monkeypatch):
    """Record real children and clean up survivors even if a test assertion fails."""
    children = []
    popen = subprocess.Popen

    def track(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", track)
    yield children
    for child in children:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)


@pytest.fixture
def held_stream(tmp_path: Path, monkeypatch) -> Iterator[Path]:
    """Keep a descendant's pipe open through the result, then wait for spool cleanup."""
    root = tmp_path.resolve()
    spools = root / "spools"
    spools.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spools))
    closed = root / "closed"
    try:
        yield root
        assert (root / "ready").exists()
        assert not closed.exists()
    finally:
        (root / "release").touch()
        deadline = time.monotonic() + 8
        # Windows venv launchers retain duplicate standard handles until exit.
        while (not closed.exists() or any(spools.iterdir())) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert closed.exists(), "descendant did not close its pipe"
        assert list(spools.iterdir()) == []


@pytest.fixture
def run_workflow_step(tmp_path_factory: pytest.TempPathFactory):
    """Execute rendered Actions steps from a script outside the test checkout."""
    script_file = tmp_path_factory.mktemp("workflow step") / "step.sh"
    bash = workflow_bash()

    def run(script: str, *, cwd: Path, env: Mapping[str, str], timeout: int) -> CompletedProcess[bytes]:
        script_file.write_text(script, encoding="utf-8", newline="\n")
        return run_subprocess(
            [bash, "--noprofile", "--norc", "-eo", "pipefail", script_file.as_posix()],
            cwd=cwd,
            env={**env, "BASH_ENV": ""},
            stdin=DEVNULL,
            capture_output=True,
            timeout=timeout,
        )

    return run
