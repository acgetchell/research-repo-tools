"""Shared controls for pinned tools and disposable Git test fixtures."""

import os
from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from pathlib import Path
from subprocess import DEVNULL, CompletedProcess
from subprocess import run as run_subprocess

import pytest

from tests.fixture_environment import git_environment, rust_channel, workflow_bash


@pytest.fixture(scope="session", autouse=True)
def pinned_rust_toolchain() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("RUSTUP_TOOLCHAIN", rust_channel())
        yield


@pytest.fixture
def git_mutations_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.environ.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == "1":
        pytest.skip("Git mutations disabled by RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS=1")
    environment = git_environment()
    for name in tuple(os.environ):
        if name.upper().startswith("GIT_"):
            monkeypatch.delenv(name)
    for name, value in environment.items():
        if name.upper().startswith("GIT_"):
            monkeypatch.setenv(name, value)


@pytest.fixture
def resources() -> Iterator[ExitStack]:
    """Release test-owned contexts and callbacks even when setup fails."""
    with ExitStack() as stack:
        yield stack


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
