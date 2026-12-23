"""Shared inputs and provider models for checkout and installed consumer tests."""

import errno
import http.client
import importlib.util
import io
import os
import shutil
import socket
import subprocess
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

from tests.doubles import attribute, returns
from tests.fixture_environment import GIT_FIXTURE_CONFIG, fixture_git_arguments, git_environment

FIXTURES = Path(__file__).resolve().parent
VENV_PYTHON = "Scripts/python.exe" if os.name == "nt" else "bin/python"


def probe_venv(environment: Path, *args: str, cwd: Path | None = None, timeout: int = 30) -> str:
    """Read the selected environment without importing packages into the pytest worker."""
    return subprocess.check_output(
        [environment / VENV_PYTHON, "-I", "-B", "-X", "utf8", FIXTURES / "consumer_environment.py", *args],
        cwd=cwd,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        timeout=timeout,
    ).strip()


def fixture_git(root: Path, *args: str, input: bytes | None = None, env: Mapping[str, str] | None = None) -> bytes:
    """Run Git with isolated defaults or an explicit fixture environment. Preserve stdout bytes."""
    from research_repo_tools.process import run_git_bytes

    return run_git_bytes(fixture_git_arguments(*args), cwd=root, env=git_environment() if env is None else env, input=input, timeout=60).stdout


def fixture_git_text(root: Path, *args: str, env: Mapping[str, str] | None = None) -> str:
    """Read a UTF-8 value such as a revision, with surrounding whitespace removed."""
    return fixture_git(root, *args, env=env).decode("utf-8").strip()


def commit_fixture_tree(root: Path, message: str, *, env: Mapping[str, str] | None = None) -> None:
    """Stage and commit the current contents of a disposable checkout."""
    fixture_git(root, "add", ".", env=env)
    fixture_git(root, "commit", "-m", message, env=env)


def configure_fixture_git(root: Path) -> None:
    """Persist local defaults when the application itself must create commits or tags."""
    for name, value in GIT_FIXTURE_CONFIG.items():
        fixture_git(root, "config", "--local", name, value)


def link_directory(link: Path, target: Path) -> None:
    """Create a real directory link without needing Windows symlink privileges."""
    assert target.is_dir()
    if os.name == "nt":
        # Keep temporary paths outside cmd.exe. Only fixture-relative names reach mklink.
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", link.name, os.path.relpath(target, link.parent)],
            cwd=link.parent,
            check=True,
            capture_output=True,
            timeout=60,
        )
        assert link.is_junction() and not link.is_symlink()
    else:
        link.symlink_to(target, target_is_directory=True)
        assert link.is_symlink()
    assert link.samefile(target)


def http_response(url: str, payload: bytes) -> http.client.HTTPResponse:
    """Parse the supplied HTTP bytes with the real response framing code."""
    with socket.socket() as transport, attribute(socket.socket, "makefile", returns(io.BytesIO(payload))):
        response = http.client.HTTPResponse(transport)
        response.url = url
        response.begin()
        return response


def load_script(path: Path) -> ModuleType:
    """Load a fresh repository script for one test without sharing module state."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def snapshot(root: Path) -> dict[str, bytes]:
    """Capture exact file bytes by portable paths relative to the fixture root."""
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@contextmanager
def deny_scan(directory: Path) -> Generator[None]:
    """Model an unreadable directory independently of host permissions and user privileges."""
    assert directory.is_dir()
    scandir = os.scandir

    def scan(path):
        if isinstance(path, (str, os.PathLike)) and Path(path) == directory:
            raise PermissionError(errno.EACCES, "denied inventory", str(directory))
        return scandir(path)

    with attribute(os, "scandir", scan):
        yield


@contextmanager
def directory_alias(target: Path, alias: Path) -> Generator[None]:
    """Exercise native directory aliases where available, or model their samefile identity."""
    assert target.is_dir(), f"missing target directory: {target}"
    if alias.exists():
        assert alias.samefile(target), f"{alias} exists but refers to a different directory than {target}"
        yield
        return

    alias.mkdir()
    samefile = Path.samefile

    def identity(path: Path, other: Path | str) -> bool:
        peer = Path(other)
        return (path == alias and peer == target) or (path == target and peer == alias) or samefile(path, other)

    try:
        with attribute(Path, "samefile", identity):
            yield
    finally:
        if alias.exists():
            shutil.rmtree(alias)
