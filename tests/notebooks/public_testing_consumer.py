"""Public notebook integration helpers, also exercised after wheel/sdist install."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import warnings
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import override

import psutil
import pytest

from research_repo_tools.notebook_testing import isolated_project
from research_repo_tools.process import run_command
from tests.doubles import attribute, substitute, temporary_mapping
from tests.fixtures import directory_alias


def async_failure(error):
    async def fail(*args, **kwargs):
        raise error

    return fail


class TestNotebookProject:
    @pytest.fixture(autouse=True)
    def prepare_notebook_project(self, resources):
        resources.enter_context(warnings.catch_warnings())
        warnings.filterwarnings("error", message="Proactor event loop does not implement add_reader", category=RuntimeWarning)
        self.temporary = tempfile.TemporaryDirectory(prefix="notebook integration 分析 ")
        resources.callback(self.temporary.cleanup)
        self.parent = Path(self.temporary.name).resolve()
        self.source = self.parent / "source"
        self.source.mkdir()
        uv = run_command("uv", ["--version"]).stdout.split()[1]
        manifest = (
            '[project]\nname="notebook-fixture"\nversion="0.0.0"\nrequires-python=">=3.15"\n'
            "[dependency-groups]\nanalysis=[]\n"
            f'[tool.uv]\nrequired-version="=={uv}"\n'
            '[tool.research-repo-tools.notebooks]\ngroup="analysis"\ntimeout=30\n'
            '[tool.research-repo-tools.toolchain.cargo]\ngit-cliff="2.14.1"\n'
            '[tool.research-repo-tools.toolchain.binaries]\ngitleaks="8.30.1"\n'
        )
        self.metadata = {"pyproject.toml": manifest.replace("\n", "\r\n").encode(), ".python-version": b"3.15\r\n", "uv.lock": b"version=1\r\n"}
        for name, data in self.metadata.items():
            (self.source / name).write_bytes(data)
        # Even an irrelevant/unavailable native toolchain must not enter the fixture.
        (self.source / "rust-toolchain.toml").write_bytes(b"not parsed by notebook fixture\n")
        self.relative = Path("notebooks/analysis with spaces.ipynb")
        (self.source / self.relative).parent.mkdir()

    def write_notebook(self, source):
        node = {
            "nbformat": 4,
            "nbformat_minor": 5,
            "metadata": {"kernelspec": {"name": "unavailable", "display_name": "Ignored", "language": "python"}},
            "cells": [{"cell_type": "code", "id": "integration-cell", "metadata": {}, "source": source, "outputs": [], "execution_count": None}],
        }
        data = (json.dumps(node, ensure_ascii=False) + "\r\n").encode("utf-8")
        (self.source / self.relative).write_bytes(data)
        return data

    def project(self, paths=None, **kwargs):
        return isolated_project(self.source, [self.relative] if paths is None else paths, parent=self.parent, environment=Path(sys.prefix), **kwargs)

    def test_real_kernel_borrows_interpreter_preserves_sources_and_returns_artifacts(self):
        original = self.write_notebook(
            "import json, os, sys\nfrom pathlib import Path\nfrom ipykernel.connect import get_connection_info\n"
            "connection = get_connection_info(unpack=True)\n"
            "assert 'prior_run' not in globals()\nprior_run = True\n"
            "assert 'RRT_TEST_REMOVE' not in os.environ\n"
            "print(json.dumps({'python': sys.executable, 'cwd': str(Path.cwd()), 'input': Path('input.bin').read_bytes().hex(), "
            "'pid': os.getpid(), 'transport': connection['transport'], 'address': connection['ip'], "
            "'value': os.environ['RRT_TEST_VALUE'], 'backend': os.environ['MPLBACKEND'], "
            "'history': str(get_ipython().history_manager.hist_file), "
            "'history_files': [p.name for p in Path(os.environ['IPYTHONDIR']).rglob('history.sqlite*')]}))\n"
        )
        inputs = self.source / "work/input.bin"
        inputs.parent.mkdir()
        inputs.write_bytes(b"exact\r\n\x00\xff")
        with temporary_mapping(os.environ, {"RRT_TEST_REMOVE": "parent-value", "UV_PROJECT_ENVIRONMENT": "unrelated-environment"}):
            before = dict(os.environ)
            with self.project([self.relative, Path("work/input.bin")]) as project:
                workspace = project.root.parent
                assert not (project.root / "rust-toolchain.toml").exists()
                assert not (project.root / ".venv").exists()
                for name, content in self.metadata.items():
                    assert (project.root / name).read_bytes() == content
                socket_directories = set()
                for _ in range(2):
                    removed = "rrt_test_remove" if os.name == "nt" else "RRT_TEST_REMOVE"
                    result = project.execute(self.relative, cwd=Path("work"), env={removed: None, "RRT_TEST_VALUE": "分析 value"})
                    assert result.returncode == 0, result.report
                    assert json.loads(result.report_path.read_bytes()) == result.report
                    assert result.report["source_sha256"] == hashlib.sha256(original).hexdigest()
                    assert result.report["lock_sha256"] == hashlib.sha256(self.metadata["uv.lock"]).hexdigest()
                    assert result.notebook_path.is_relative_to(project.artifacts)
                    output = json.loads(result.notebook_path.read_bytes())["cells"][0]["outputs"][0]["text"]
                    observed = json.loads(output)
                    if os.name == "posix":
                        assert observed["transport"] == "ipc"
                        socket_dir = Path(observed["address"]).parent
                        assert socket_dir not in socket_directories
                        assert not socket_dir.exists(), "kernel socket directory survived execution"
                        socket_directories.add(socket_dir)
                    assert Path(observed["python"]) == Path(sys.executable)
                    assert Path(observed["cwd"]) == project.root / "work"
                    assert observed["input"] == inputs.read_bytes().hex()
                    assert (observed["value"], observed["backend"]) == ("分析 value", "Agg")
                    assert observed["history"] == ":memory:"
                    assert observed["history_files"] == []
                    assert not psutil.pid_exists(observed["pid"]), "kernel process survived successful execution"
                    assert list(project.artifacts.glob("research-notebook-*")) == []
                    assert result.source.read_bytes() == original
                assert dict(os.environ) == before
            assert not workspace.exists()
            assert dict(os.environ) == before
            with pytest.raises(ValueError, match="context has ended"):
                project.execute(self.relative)
        assert (self.source / self.relative).read_bytes() == original
        assert {name: (self.source / name).read_bytes() for name in self.metadata} == self.metadata

    def test_failed_execution_and_exceptional_cleanup_preserve_parent(self, capsys):
        original = self.write_notebook(
            "import os\nfrom pathlib import Path\nPath('kernel.pid').write_bytes(str(os.getpid()).encode('ascii'))\n"
            "# PRIVATE_SOURCE\nprint('PRIVATE_' + 'OUTPUT')\nraise ValueError('consumer assertion failed')\n"
        )
        before = dict(os.environ)
        workspace = None
        with pytest.raises(RuntimeError, match="test failure"):
            with self.project() as project:
                workspace = project.root.parent
                result = project.execute(self.relative, env={"RRT_TEST_VALUE": "child-only"})
                assert result.returncode == 1
                assert result.report["failed_cell"] == {"index": 1, "id": "integration-cell"}
                assert "consumer assertion failed" in result.report["error"]["message"]
                assert json.loads(result.report_path.read_bytes()) == result.report
                stderr = capsys.readouterr().err
                assert "consumer assertion failed" in stderr
                for marker in ("PRIVATE_SOURCE", "PRIVATE_OUTPUT"):
                    assert marker in result.notebook_path.read_text(encoding="utf-8")
                    assert marker not in stderr and marker not in json.dumps(result.report)
                assert not psutil.pid_exists(int((project.root / "kernel.pid").read_bytes())), "kernel process survived cell error"
                assert list(project.artifacts.glob("research-notebook-*")) == []
                raise RuntimeError("test failure")
        assert workspace is not None
        assert not workspace.exists()
        assert dict(os.environ) == before
        assert (self.source / self.relative).read_bytes() == original
        assert Path(sys.executable).is_file()

    def test_timeout_returns_failed_report(self):
        original = self.write_notebook(
            "import os, time\nfrom pathlib import Path\nPath('kernel.pid').write_bytes(str(os.getpid()).encode('ascii'))\ntime.sleep(10)\n"
        )
        with self.project() as project:
            result = project.execute(self.relative, timeout=1)
            assert result.returncode == 1
            assert result.report["error"]["type"] == "CellTimeoutError"
            assert result.report["timeout"] == 1
            assert list(project.artifacts.glob("research-notebook-*")) == []
            assert result.source.read_bytes() == original
            assert not psutil.pid_exists(int((project.root / "kernel.pid").read_bytes())), "kernel process survived timeout"

    def test_sync_execution_inside_running_loop_preserves_caller_subprocess_support(self):
        original = self.write_notebook("print('fresh kernel inside caller loop')\n")

        async def caller():
            loop = asyncio.get_running_loop()
            with self.project() as project:
                result = project.execute(self.relative)
                assert result.returncode == 0, result.report
                assert result.source.read_bytes() == original
                assert list(project.artifacts.glob("research-notebook-*")) == []
            assert asyncio.get_running_loop() is loop
            # Windows' default Proactor loop must retain subprocess support;
            # the selector used for Jupyter belongs only to the execution scope.
            process = await asyncio.create_subprocess_exec(sys.executable, "-c", "print('caller loop intact')", stdout=asyncio.subprocess.PIPE)
            stdout, _stderr = await asyncio.wait_for(process.communicate(), timeout=30)
            assert process.returncode == 0
            assert stdout.strip() == b"caller loop intact"

        with asyncio.Runner(loop_factory=asyncio.EventLoop) as runner:
            runner.run(caller())

    def test_partial_kernel_startup_is_cleaned_before_returning_a_failed_report(self):
        from jupyter_client import AsyncKernelManager
        from jupyter_client.provisioning.local_provisioner import LocalProvisioner

        original = self.write_notebook("print('successful retry')\n")
        processes = []

        start_kernel = AsyncKernelManager.start_kernel

        async def fail_after_start(self: AsyncKernelManager, **kwargs):
            await start_kernel(self, **kwargs)
            assert isinstance(self.provisioner, LocalProvisioner) and self.provisioner.process is not None
            processes.append(self.provisioner.process)
            raise RuntimeError("failure after native kernel launch")

        with self.project() as project:
            with attribute(AsyncKernelManager, "start_kernel", fail_after_start):
                result = project.execute(self.relative)
            assert result.returncode == 1
            assert result.report["error"]["message"] == "failure after native kernel launch"
            assert result.report["failed_cell"] is None
            assert len(processes) == 1
            assert processes[0].poll() is not None, "kernel survived partial startup"
            assert not psutil.pid_exists(processes[0].pid)
            assert list(project.artifacts.glob("research-notebook-*")) == []
            assert result.source.read_bytes() == original
            result = project.execute(self.relative)
            assert result.returncode == 0, result.report

    def test_execution_and_cleanup_errors_are_both_retained_in_the_report(self):
        original = self.write_notebook("print('not executed')\n")
        startup = ValueError("original notebook startup failure")
        cleanup = OSError("kernel cleanup failure")
        with self.project() as project:
            with (
                substitute("nbclient.NotebookClient.async_execute", async_failure(startup)),
                substitute("nbclient.NotebookClient._async_cleanup_kernel", async_failure(cleanup)),
            ):
                result = project.execute(self.relative)
            assert result.returncode == 1
            assert result.report["error"]["type"] == "ExceptionGroup"
            assert str(startup) in result.report["error"]["message"]
            assert str(cleanup) in result.report["error"]["message"]
            assert json.loads(result.report_path.read_bytes()) == result.report
            assert result.source.read_bytes() == original
            assert list(project.artifacts.glob("research-notebook-*")) == []

    @pytest.mark.parametrize("cell_fails", [False, True], ids=["cleanup-only", "cell-and-cleanup"])
    def test_kernel_cleanup_failure_preserves_cell_outcome(self, cell_fails):
        from nbclient import NotebookClient

        last_statement = "raise ValueError('original cell failure')" if cell_fails else "print('cell completed')"
        original = self.write_notebook(
            f"import os\nfrom pathlib import Path\nPath('kernel.pid').write_bytes(str(os.getpid()).encode('ascii'))\n# PRIVATE_SOURCE\n{last_statement}\n"
        )
        native_cleanup = NotebookClient._async_cleanup_kernel
        cleanups = []

        async def cleanup(client):
            await native_cleanup(client)
            cleanups.append(True)
            raise OSError("failure after native kernel cleanup")

        with self.project() as project:
            with attribute(NotebookClient, "_async_cleanup_kernel", cleanup):
                result = project.execute(self.relative)
            assert result.returncode == 1
            assert result.report["status"] == "failed"
            assert json.loads(result.report_path.read_bytes()) == result.report
            assert "failure after native kernel cleanup" in result.report["error"]["message"]
            assert "PRIVATE_SOURCE" not in result.report["error"]["message"]
            assert cleanups == [True]
            if cell_fails:
                assert result.report["failed_cell"] == {"index": 1, "id": "integration-cell"}
                assert result.report["error"]["type"] == "ExceptionGroup"
                assert "original cell failure" in result.report["error"]["message"]
            else:
                cell = json.loads(result.notebook_path.read_bytes())["cells"][0]
                assert cell["outputs"][0]["text"] == "cell completed\n"
                assert result.report["failed_cell"] is None
                assert result.report["error"]["type"] == "OSError"
            assert not psutil.pid_exists(int((project.root / "kernel.pid").read_bytes()))
            assert result.source.read_bytes() == original

    def test_cancellation_is_not_converted_to_an_ordinary_cleanup_failure(self):
        original = self.write_notebook("print('not executed')\n")
        cancellation = asyncio.CancelledError("execution cancelled")
        cleanup = OSError("kernel cleanup failure")
        with self.project() as project:
            with (
                substitute("nbclient.NotebookClient.async_execute", async_failure(cancellation)),
                substitute("nbclient.NotebookClient._async_cleanup_kernel", async_failure(cleanup)),
                pytest.raises(BaseExceptionGroup) as caught,
            ):
                project.execute(self.relative)
            assert caught.value.exceptions == (cancellation, cleanup)
            assert (project.root / self.relative).read_bytes() == original
            assert list(project.artifacts.rglob("*.report.json")) == []
            assert list(project.artifacts.glob("research-notebook-*")) == []

    def test_caller_interruption_preserves_worker_cleanup_failure(self):
        original = self.write_notebook("print('not executed')\n")
        started = threading.Event()
        loops = []
        interrupted = KeyboardInterrupt("caller interrupted")
        cleanup = OSError("worker kernel cleanup failed")

        async def execute(**kwargs):
            loops.append(asyncio.get_running_loop())
            started.set()
            await asyncio.sleep(10)

        class InterruptedSubmission(ThreadPoolExecutor):
            @override
            def submit(self, fn, /, *args, **kwargs):
                super().submit(fn, *args, **kwargs)
                if not started.wait(10):
                    raise AssertionError("notebook worker did not start")
                raise interrupted

        with self.project() as project:
            with (
                substitute("research_repo_tools.notebooks.ThreadPoolExecutor", InterruptedSubmission),
                substitute("nbclient.NotebookClient.async_execute", staticmethod(execute)),
                substitute("nbclient.NotebookClient._async_cleanup_kernel", async_failure(cleanup)),
                pytest.raises(BaseExceptionGroup) as caught,
            ):
                project.execute(self.relative)
            assert caught.value.exceptions[0] is interrupted
            worker = caught.value.exceptions[1]
            assert isinstance(worker, BaseExceptionGroup)
            assert isinstance(worker.exceptions[0], asyncio.CancelledError)
            assert worker.exceptions[1] is cleanup
            assert loops[0].is_closed()
            assert not any(thread.name.startswith("notebook-execution") for thread in threading.enumerate())
            assert (project.root / self.relative).read_bytes() == original
            assert list(project.artifacts.rglob("*.report.json")) == []

    def test_interrupted_submission_cleans_the_real_kernel_and_workspace(self):
        from jupyter_client import AsyncKernelManager
        from jupyter_client.provisioning.local_provisioner import LocalProvisioner

        original = self.write_notebook("import time\nfrom pathlib import Path\ntime.sleep(5)\nPath('completed').write_bytes(b'done')\n")
        started = threading.Event()
        processes = []

        start_kernel = AsyncKernelManager.start_kernel

        async def signal_after_start(self: AsyncKernelManager, **kwargs):
            await start_kernel(self, **kwargs)
            assert isinstance(self.provisioner, LocalProvisioner) and self.provisioner.process is not None
            processes.append(self.provisioner.process)
            started.set()

        class InterruptedSubmission(ThreadPoolExecutor):
            @override
            def submit(self, fn, /, *args, **kwargs):
                super().submit(fn, *args, **kwargs)
                if not started.wait(30):
                    raise AssertionError("kernel did not start before the submission interrupt")
                raise KeyboardInterrupt

        with self.project() as project:
            workspace = project.root.parent
            with (
                attribute(AsyncKernelManager, "start_kernel", signal_after_start),
                substitute("research_repo_tools.notebooks.ThreadPoolExecutor", InterruptedSubmission),
                pytest.raises(KeyboardInterrupt),
            ):
                project.execute(self.relative)
            assert len(processes) == 1
            assert processes[0].poll() is not None, "kernel survived interrupted submission"
            assert not psutil.pid_exists(processes[0].pid)
            assert not (project.root / "completed").exists(), "interrupted notebook ran to completion"
            assert list(project.artifacts.glob("research-notebook-*")) == []
            assert (project.root / self.relative).read_bytes() == original
        assert not workspace.exists()
        assert (self.source / self.relative).read_bytes() == original

    def test_bad_selection_and_environment_fail_before_creating_a_workspace(self, subtests):
        self.write_notebook("pass\n")
        before = set(self.parent.iterdir())
        for path in (Path("../outside.ipynb"), Path("missing.ipynb"), Path("notebooks"), Path("rust-toolchain.toml"), self.parent / "outside.ipynb"):
            with subtests.test(path=path), pytest.raises(ValueError), self.project([path]):
                pytest.fail("invalid fixture was yielded")
        with (
            pytest.raises(ValueError, match="selected locked environment"),
            isolated_project(self.source, [self.relative], parent=self.parent, environment=self.parent / "different-environment"),
        ):
            pytest.fail("wrong interpreter accepted")
        with (
            pytest.raises(ValueError, match="outside the source"),
            isolated_project(self.source, [self.relative], parent=self.source, environment=Path(sys.prefix)),
        ):
            pytest.fail("source project used for scratch")
        assert set(self.parent.iterdir()) == before

    def test_root_toolchain_case_aliases_are_excluded_without_copying(self, subtests):
        original = (self.source / "rust-toolchain.toml").read_bytes()
        for name in ("RUST-TOOLCHAIN.TOML", "Rust-Toolchain.toml"):
            with subtests.test(name=name):
                path = self.source / name
                if not path.exists():
                    path.write_bytes(original)
                before = set(self.parent.iterdir())
                with pytest.raises(ValueError, match="exclude toolchain/environment state"), self.project([Path(name)]):
                    pytest.fail("case alias of native toolchain was copied")
                assert path.read_bytes() == original
                assert (self.source / "rust-toolchain.toml").read_bytes() == original
                assert set(self.parent.iterdir()) == before

    def test_parent_aliases_cannot_enter_source_or_borrowed_environment(self, subtests):
        original = self.write_notebook("pass\n")
        environment = Path(sys.prefix).resolve()
        for root, alias in ((self.source, self.parent / "SOURCE"), (environment, self.parent / "borrowed environment alias")):
            with subtests.test(root=root), directory_alias(root, alias):
                before = set(alias.iterdir())
                with (
                    pytest.raises(ValueError, match="outside the source project and borrowed environment"),
                    isolated_project(self.source, [self.relative], parent=alias, environment=environment),
                ):
                    pytest.fail("an aliased source or environment parent was accepted")
                assert set(alias.iterdir()) == before
                assert (self.source / self.relative).read_bytes() == original

    def test_execution_rejects_escaping_paths_bad_env_and_wrong_python(self, subtests):
        self.write_notebook("pass\n")
        before = dict(os.environ)
        with self.project() as project:
            for options in ({"cwd": Path("..")}, {"cwd": self.source}, {"env": {"BAD=NAME": "value"}}, {"timeout": False}):
                with subtests.test(options=options), pytest.raises(ValueError):
                    project.execute(self.relative, **options)
            with pytest.raises(ValueError):
                project.execute(self.source / self.relative)
            (project.root / ".python-version").write_bytes(b"3.99\n")
            with pytest.raises(ValueError, match="declared Python version"):
                project.execute(self.relative)
            assert list(project.artifacts.iterdir()) == []
        assert dict(os.environ) == before

    def test_links_cannot_redirect_copies_execution_or_artifacts(self):
        self.write_notebook("pass\n")
        external = self.parent / "external"
        external.mkdir()
        sentinel = external / "sentinel"
        sentinel.write_bytes(b"untouched\r\n")

        def link(path):
            if os.name == "nt":
                subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(path), str(external)], check=True, capture_output=True, timeout=30)
                assert path.is_junction()
            else:
                path.symlink_to(external, target_is_directory=True)
                assert path.is_symlink()
            assert path.resolve() == external

        link(self.source / "linked")
        with pytest.raises(ValueError, match="contain links"), self.project([Path("linked/sentinel")]):
            pytest.fail("linked input accepted")
        with self.project() as project:
            link(project.root / "linked")
            with pytest.raises(ValueError, match="contain links"):
                project.execute(self.relative, cwd=Path("linked"))
            project.artifacts.rmdir()
            link(project.artifacts)
            with pytest.raises(ValueError, match="replaced with links"):
                project.execute(self.relative)
        assert sentinel.read_bytes() == b"untouched\r\n"
        assert set(external.iterdir()) == {sentinel}
