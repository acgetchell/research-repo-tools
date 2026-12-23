"""Public sync, launch and reset contracts for native checkout and isolated installations."""

import contextlib
import io
import json
import os
import tempfile
from importlib.metadata import distribution
from pathlib import Path

import pytest

from research_repo_tools.changelog import template
from research_repo_tools.cli import main
from research_repo_tools.config import load, parse
from research_repo_tools.notebook_workflows import launch, reset
from research_repo_tools.process import run_command
from research_repo_tools.toml_source import string_literal
from tests.doubles import temporary_mapping
from tests.fixture_environment import uv_environment
from tests.fixtures import FIXTURES, fixture_git, fixture_git_text


class Consumer:
    @pytest.fixture(autouse=True)
    def prepare_consumer(self, resources):
        self.temporary = tempfile.TemporaryDirectory(prefix="workflow consumer 分析 ")
        resources.callback(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main(["--root", str(self.root), "notebooks", *args])
        return status, out.getvalue(), err.getvalue()


class TestSync(Consumer):
    def test_isolated_launcher_registers_only_the_selected_project_kernel(self):
        # Use this checkout or the local wheel/sdist under test, never a published CLI.
        origin = distribution("research-repo-tools").origin
        assert origin is not None
        source = Path.from_uri(origin.url)
        # uv can reuse a cached directory build across edits to Python source.
        editable = ", editable=true" if source.is_dir() else ""
        uv = run_command("uv", ["--version"]).stdout.split()[1]
        env = uv_environment(Path(run_command("uv", ["cache", "dir"]).stdout.strip()))
        env["UV_PYTHON_INSTALL_DIR"] = run_command("uv", ["python", "dir"], env=env).stdout.strip()
        (self.root / "pyproject.toml").write_text(
            '[project]\nname="sync-fixture"\nversion="0.0.0"\nrequires-python=">=3.15"\n'
            '[dependency-groups]\ntooling=["research-repo-tools"]\ndev=[]\nanalysis=["research-repo-tools[notebooks]"]\n'
            f'[tool.uv]\npackage=false\ndefault-groups=[]\nrequired-version="=={uv}"\n'
            f"[tool.uv.sources]\nresearch-repo-tools={{path={string_literal(str(source))}{editable}}}\n"
            '[tool.research-repo-tools.notebooks]\ngroup="analysis"\n',
            encoding="utf-8",
            newline="\n",
        )
        (self.root / ".python-version").write_bytes(b"3.15\n")
        (self.root / "justfile").write_text(template("justfile"), encoding="utf-8", newline="\n")
        # A project module must not shadow the installed kernel command.
        (self.root / "ipykernel.py").touch()
        run_command("uv", ["lock", "--managed-python"], cwd=self.root, env=env)
        lock = (self.root / "uv.lock").read_bytes()
        launcher = ["run", "--isolated", "--locked", "--managed-python", "--only-group", "tooling", "research-repo-tools", "notebooks", "sync"]
        for selected in ("chosen environment", ".venv"):
            child = env if selected == ".venv" else {**env, "UV_PROJECT_ENVIRONMENT": selected}
            environment = self.root / selected
            assert not environment.exists()
            python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            kernel = environment / "share/jupyter/kernels/research-repo-tools/kernel.json"
            for command, args in (("uv", launcher), ("just", ["notebook-sync"])):
                if command == "just":
                    kernel.unlink()  # Require the recipe to register the kernel itself.
                result = run_command(command, args, cwd=self.root, env=child, check=False)
                assert result.returncode == 0, result.stderr
                assert "VIRTUAL_ENV" not in result.stderr, result.stderr
                if command == "just":
                    assert " ".join(["uv", *launcher]) in result.stderr
                assert python.is_file() and Path(json.loads(kernel.read_bytes())["argv"][0]) == python
                assert (self.root / "uv.lock").read_bytes() == lock
                if selected != ".venv":
                    assert not (self.root / ".venv").exists()

        # uv reads a project environment file as a pointer and diagnoses its target.
        blocked = self.root / "blocked"
        blocked.write_bytes(b"not an environment")
        failure = run_command("uv", launcher, cwd=self.root, env={**env, "UV_PROJECT_ENVIRONMENT": blocked.name}, check=False)
        assert failure.returncode == 1, failure.stderr
        assert "sync --locked --managed-python" in failure.stderr
        assert "not an environment" in failure.stderr and "pyvenv.cfg" in failure.stderr
        assert blocked.read_bytes() == b"not an environment"


class TestLaunch(Consumer):
    def test_selected_notebook_rejections_preserve_files_and_do_not_create_scratch(self, subtests):
        selected = self.root / "selected.ipynb"
        selected.write_bytes(b"original notebook\r\n")
        for path in ("", "missing.ipynb", "../selected.ipynb", "notes/../selected.ipynb", str(self.root.parent / "outside.ipynb"), "--ServerApp.port=9999"):
            with subtests.test(path=path), pytest.raises(ValueError):
                launch(parse({}, root=self.root), notebook=path)
        assert selected.read_bytes() == b"original notebook\r\n"
        assert not (self.root / "target").exists()
        status, _out, err = self.run_cli("launch", "missing.ipynb")
        assert status == 1
        assert "existing .ipynb file" in err

    def test_selected_notebook_symlink_is_rejected_before_launch(self, resources):
        target = self.root.parent / (self.root.name + "-outside.ipynb")
        target.write_bytes(b"outside notebook\r\n")
        resources.callback(target.unlink)
        alias = self.root / "alias.ipynb"
        try:
            alias.symlink_to(target)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                pytest.skip(f"native symlink privilege unavailable: {error}")
            raise
        spelling = alias.readlink()
        with pytest.raises(ValueError, match="symlink or junction"):
            launch(parse({}, root=self.root), notebook=alias)
        assert alias.is_symlink()
        assert alias.readlink() == spelling
        assert alias.samefile(target)
        assert target.read_bytes() == b"outside notebook\r\n"
        assert not (self.root / "target").exists()

    def test_selected_notebook_hard_link_cannot_alias_an_outside_file(self, resources):
        target = self.root.parent / (self.root.name + "-outside.ipynb")
        target.write_bytes(b"outside notebook\r\n")
        resources.callback(target.unlink)
        alias = self.root / "alias.ipynb"
        alias.hardlink_to(target)
        assert alias.samefile(target)
        with pytest.raises(ValueError, match="hard-link aliases"):
            launch(parse({}, root=self.root), notebook=alias)
        assert target.read_bytes() == b"outside notebook\r\n"
        assert alias.samefile(target)
        assert not (self.root / "target").exists()

    def test_windows_reserved_scratch_names_fail_before_sync(self, subtests):
        if os.name != "nt":
            pytest.skip("native Windows path validation")
        for scratch in ("CON", "aux.txt", "file:stream", "tail.", "tail ", "new\nline"):
            with subtests.test(scratch=scratch), pytest.raises(ValueError, match="reserved on Windows"):
                launch(parse({}, root=self.root), scratch_dir=scratch)
        assert not (self.root / "target").exists()

    def test_launch_rejects_symlink_environment_overrides_before_sync(self):
        target = self.root / "environment"
        target.mkdir()
        sentinel = target / "retained"
        sentinel.write_bytes(b"environment bytes\r\n\xff")
        alias = self.root / "alias"
        try:
            alias.symlink_to(target, target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                pytest.skip(f"native symlink privilege unavailable: {error}")
            raise
        original_link = alias.readlink()
        assert alias.samefile(target)
        with temporary_mapping(os.environ, {"UV_PROJECT_ENVIRONMENT": "alias"}):
            with pytest.raises(ValueError, match="symlink or junction"):
                launch(parse({}, root=self.root))
        assert alias.is_symlink()
        assert alias.readlink() == original_link
        assert alias.samefile(target)
        assert list(target.iterdir()) == [sentinel]
        assert sentinel.read_bytes() == b"environment bytes\r\n\xff"
        assert not (self.root / "target").exists()

    def test_launch_rejects_external_project_environments_before_sync(self, subtests):
        for environment in (str(self.root.parent / "outside-env"), str(self.root)):
            with subtests.test(environment=environment), temporary_mapping(os.environ, {"UV_PROJECT_ENVIRONMENT": environment}):
                with pytest.raises(ValueError, match="below the consumer root"):
                    launch(parse({}, root=self.root))
        assert not (self.root / "target").exists()

    def test_launch_cannot_use_the_managed_tool_cache_as_scratch(self):
        cache = self.root / "managed-tools"
        cache.mkdir()
        sentinel = cache / "tool"
        sentinel.write_bytes(b"managed tool")
        with temporary_mapping(os.environ, {"RESEARCH_REPO_TOOLS_HOME": str(cache)}):
            with pytest.raises(ValueError, match="protected project path"):
                launch(parse({}, root=self.root), scratch_dir="managed-tools")
        assert sentinel.read_bytes() == b"managed tool"

    def test_locked_launch_uses_selected_group_browser_private_caches_and_project_interpreter(self, tmp_path, capfdbinary):
        uv = run_command("uv", ["--version"]).stdout.split()[1]
        (self.root / "pyproject.toml").write_text(
            '[project]\nname="launch-fixture"\nversion="0.0.0"\nrequires-python=">=3.15"\n'
            "[dependency-groups]\ndev=[]\nanalysis=[]\n[tool.uv]\npackage=false\n"
            f'required-version="=={uv}"\n[tool.research-repo-tools.notebooks]\ngroup="analysis"\n'
            '[tool.research-repo-tools.notebooks.lab]\nbrowser=true\nscratch-dir="scratch with spaces"\n',
            encoding="utf-8",
            newline="\n",
        )
        (self.root / ".python-version").write_bytes(b"3.15\n")
        # A stand-in server records the real uv/Python argv and native environment.
        # It requires no browser, socket, JupyterLab installation, or user settings.
        (self.root / "jupyterlab.py").write_bytes((FIXTURES / "consumer_arguments.py").read_bytes())
        env = uv_environment(tmp_path / "uv-cache")
        env.update(UV_PROJECT_ENVIRONMENT="environment with spaces", RRT_LAB_EXIT="0")
        run_command("uv", ["lock", "--managed-python"], cwd=self.root, env=env)
        run_command("uv", ["sync", "--locked", "--managed-python", "--group", "analysis"], cwd=self.root, env=env)
        original_lock = (self.root / "uv.lock").read_bytes()
        selected = self.root / "notebooks/analysis 分析 #%.ipynb"
        selected.parent.mkdir()
        selected.write_bytes(b"original notebook\r\n")
        selection_argument = "--ServerApp.default_url=/lab/tree/notebooks/analysis%20%E5%88%86%E6%9E%90%20%23%25.ipynb"
        with temporary_mapping(os.environ, {**env, "UV_PROJECT": "/unrelated-project", "IPYTHONDIR": "parent-ipython"}, clear=True):
            before = dict(os.environ)
            assert launch(load(root=self.root)) == 0
            assert dict(os.environ) == before
            observed = json.loads(capfdbinary.readouterr().out)
            assert "--ServerApp.open_browser=True" in observed["args"]
            assert Path(observed["prefix"]) == self.root / "environment with spaces"
            assert Path(observed["cwd"]) == self.root
            assert Path(observed["group"]) == self.root / "environment with spaces"
            for directory in observed["caches"].values():
                assert Path(directory).is_relative_to(self.root / "scratch with spaces")
                assert not Path(directory).exists()
            assert (self.root / "uv.lock").read_bytes() == original_lock
            assert not any(arg.startswith("--ServerApp.default_url=") for arg in observed["args"])
            assert launch(load(root=self.root), notebook=selected) == 0
            observed = json.loads(capfdbinary.readouterr().out)
            assert selection_argument in observed["args"]
            with temporary_mapping(os.environ, {"RRT_LAB_EXIT": "7"}):
                status, _out, err = self.run_cli("launch", str(selected.relative_to(self.root)), "--no-browser")
            assert (status, err) == (7, "")
            observed = json.loads(capfdbinary.readouterr().out)
            assert "--ServerApp.open_browser=False" in observed["args"]
            assert selection_argument in observed["args"]
            assert selected.read_bytes() == b"original notebook\r\n"
        assert list((self.root / "scratch with spaces").iterdir()) == []


class TestReset(Consumer):
    @pytest.fixture(autouse=True)
    def prepare_reset(self, prepare_consumer, git_mutations_allowed):
        fixture_git(self.root, "init", "--template=")
        self.relative = "notebooks/analysis with spaces.ipynb"
        self.path = self.root / self.relative
        self.path.parent.mkdir()
        self.original = b"revision notebook\r\n"
        self.path.write_bytes(self.original)
        (self.root / "keep.txt").write_bytes(b"tracked other file\n")
        fixture_git(self.root, "add", "--", self.relative, "keep.txt")
        fixture_git(self.root, "commit", "-m", "fixture")
        self.revision = fixture_git_text(self.root, "rev-parse", "HEAD")

    def test_preview_and_apply_restore_deleted_and_modified_index_notebooks_without_touching_index(self):
        self.path.write_bytes(b"staged notebook\r\n")
        fixture_git(self.root, "add", "--", self.relative)
        index = fixture_git(self.root, "ls-files", "--stage", "-z")
        self.path.unlink()
        other = self.root / "keep.txt"
        other.write_bytes(b"local other file")
        untracked = self.path.parent / "untracked.ipynb"
        untracked.write_bytes(b"untracked source")
        checkpoint = self.path.parent / ".ipynb_checkpoints"
        checkpoint.mkdir()
        (checkpoint / "old.ipynb").write_bytes(b"checkpoint")
        scratch = self.root / "scratch with spaces"
        scratch.mkdir()
        (scratch / "report.json").write_bytes(b"artifact")
        settings = parse(
            {"notebooks": {"reset": {"sources": ["notebooks"], "scratch": [scratch.name], "checkpoints": ["notebooks/.ipynb_checkpoints"]}}}, root=self.root
        )
        plan = reset(settings)
        assert plan.sources == (self.path,)
        assert not self.path.exists()
        assert checkpoint.is_dir() and scratch.is_dir()
        reset(settings, apply=True)
        assert self.path.read_bytes() == b"staged notebook\r\n"
        assert fixture_git(self.root, "ls-files", "--stage", "-z") == index
        assert not (checkpoint.exists() or scratch.exists())
        assert other.read_bytes() == b"local other file"
        assert untracked.read_bytes() == b"untracked source"

    def test_revision_restore_pins_the_tree_and_preserves_index_and_unselected_sources(self):
        self.path.write_bytes(b"staged replacement")
        fixture_git(self.root, "add", "--", self.relative)
        index = fixture_git(self.root, "ls-files", "--stage", "-z")
        self.path.write_bytes(b"local replacement")
        plan = reset(parse({}, root=self.root), [Path(self.relative)], revision=self.revision, apply=True)
        assert self.path.read_bytes() == self.original
        assert plan.revision == fixture_git_text(self.root, "rev-parse", "HEAD^{tree}")
        assert fixture_git(self.root, "ls-files", "--stage", "-z") == index

    def test_literal_git_magic_spaces_and_native_newline_names(self):
        names = ["notebooks/[literal].ipynb", "notebooks/colon : name.ipynb"] if os.name != "nt" else ["notebooks/[literal].ipynb"]
        if os.name != "nt":
            names.append("notebooks/new\nline.ipynb")
        for name in names:
            (self.root / name).write_bytes(b"literal original\r\n")
        fixture_git(self.root, "add", "--", *[":(literal)" + name for name in names])
        for name in names:
            (self.root / name).unlink()
        reset(parse({}, root=self.root), [Path("notebooks")], apply=True)
        for name in names:
            assert (self.root / name).read_bytes() == b"literal original\r\n"

    def test_declared_cleanup_cannot_delete_tracked_files_or_alias_sources(self, subtests):
        for cleanup in ("notebooks", self.relative, "keep.txt", ".git", ".", "../outside"):
            with subtests.test(cleanup=cleanup):
                settings = parse({"notebooks": {"reset": {"sources": ["notebooks"], "scratch": [cleanup]}}}, root=self.root)
                with pytest.raises(ValueError):
                    reset(settings, apply=True)
                assert self.path.read_bytes() == self.original
                assert (self.root / "keep.txt").read_bytes() == b"tracked other file\n"
