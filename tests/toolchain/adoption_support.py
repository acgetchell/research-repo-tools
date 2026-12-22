"""Fresh Python-adoption consumers shared by migration and gate tests."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from research_repo_tools import _python_probe, python_baseline, toolchain
from research_repo_tools import python_adoption as adoption
from research_repo_tools.process import run_safe_command
from tests.fixtures import snapshot as snapshot


def kernel_probe(project: Path) -> list[str]:
    return _python_probe.command("kernel", str(project / ".venv/share/jupyter/kernels"), "research-repo-tools")


def installs_kernel(args: list[str]) -> bool:
    return args[:7] == ["-I", "-B", "-X", "utf8", "-m", "ipykernel", "install"]


@pytest.fixture
def consumer(tmp_path, monkeypatch):
    root = tmp_path / "consumer café with spaces"
    root.mkdir()
    text = """# consumer policy stays here
[project]
name = "consumer"
version = "1.0.0"
requires-python = ">=3.13"
[dependency-groups]
tooling = ["research-repo-tools==0.1.6"] # retained comment
notebook = ["research-repo-tools[notebooks]==0.1.6"]
dev = [{include-group="tooling"}, "ruff==0.16.9"]
[tool.uv]
required-version = "==0.12.19"
package = false
[tool.research-repo-tools.toolchain]
inherit-python = true
[tool.ruff]
target-version = "py313"
line-length = 100
[tool.ruff.lint.per-file-ignores]
"negative.py" = ["F821"]
[tool.ty.environment]
python-version = "3.13"
"""
    (root / "pyproject.toml").write_bytes(text.replace("\n", "\r\n").encode())
    (root / ".python-version").write_bytes(b"3.13\r\n")
    (root / "uv.lock").write_bytes(b"old locked resolution\r\n")
    (root / "README.md").write_bytes(b"consumer documentation\r\n")
    monkeypatch.setattr(python_baseline, "baseline", lambda: python_baseline.PythonBaseline(">=3.15", "3.15", "0.1.7"))
    monkeypatch.setattr(adoption, "select_files", lambda *_args, **_kwargs: (".python-version", "pyproject.toml", "uv.lock", "README.md"))
    monkeypatch.setattr(adoption, "get_safe_executable", lambda _: "uv")
    monkeypatch.setattr(toolchain.Runtime, "uv_status", lambda _: toolchain.Status("uv", "0.12.19", "0.12.19", "uv", True))
    monkeypatch.setattr(toolchain.Runtime, "sync", lambda _: None)
    calls = []

    def execute(command, args, *, cwd, env, **kwargs):
        calls.append((str(command), args, cwd, env))
        if args[0] == "lock":
            (cwd / "uv.lock").write_bytes(b"new locked resolution\n")
        elif args[0] == "sync" and "--check" not in args:
            environment = cwd / ".venv"
            environment.mkdir(exist_ok=True)
            (environment / "pyvenv.cfg").write_bytes(b"new managed interpreter\n")
        elif installs_kernel(args):
            path = cwd / ".venv/share/jupyter/kernels/research-repo-tools/kernel.json"
            path.parent.mkdir(parents=True)
            path.write_bytes(json.dumps({"argv": [str(command), "-m", "ipykernel_launcher", "-f", "{connection_file}"]}).encode())
        elif args == kernel_probe(cwd):
            # The fixture models uv sync, so borrow the real notebook environment for Jupyter's lookup.
            assert Path(command).parent.parent == cwd / ".venv"
            return run_safe_command(os.environ.get("RRT_TEST_NOTEBOOK_PYTHON", sys.executable), args, cwd=cwd, env=env, **kwargs)
        return subprocess.CompletedProcess([command, *args], 0, "", "")

    monkeypatch.setattr(adoption, "run_safe_command", execute)
    return root, calls
