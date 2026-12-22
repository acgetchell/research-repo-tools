"""Public CLI contract against each installed distribution and its tool extra."""

import contextlib
import io
import subprocess
import tempfile
import tomllib
from importlib.metadata import requires, version
from pathlib import Path

import pytest
from packaging.requirements import Requirement

from research_repo_tools import python_tools
from research_repo_tools.cli import main
from research_repo_tools.toml_source import string_literal
from tests.doubles import raises, substitute
from tests.fixtures import snapshot


class TestPythonTools:
    @pytest.fixture(autouse=True)
    def prepare_python_tools(self, resources) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="Python tools café ")
        resources.callback(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.pins = {}
        for raw in requires("research-repo-tools") or []:
            item = Requirement(raw)
            if item.marker and item.marker.evaluate({"extra": "python-tools"}) and item.name in {"ruff", "ty", "pytest"}:
                self.pins[item.name] = next(iter(item.specifier)).version
        assert set(self.pins) == {"ruff", "ty", "pytest"}
        self.manifest = (
            '[project]\nname="consumer"\nversion="1.0"\nrequires-python=">=3.12"\n'
            f'[dependency-groups]\ntooling=["research-repo-tools[python-tools]=={version("research-repo-tools")}"]\n'
            'dev=[{include-group="tooling"}, "ruff", "ty", "pytest"]\n'
            "[tool.research-repo-tools.toolchain]\ninherit-python-tools=true\n"
        )
        (self.root / "pyproject.toml").write_bytes(self.manifest.encode())
        self.lock = (
            'version=1\nrevision=3\nrequires-python=">=3.12"\n'
            '[[package]]\nname="consumer"\nversion="1.0"\nsource={virtual="."}\n'
            '[package.dev-dependencies]\ndev=[{name="research-repo-tools", extra=["python-tools"]}]\n'
            '[package.metadata.requires-dev]\ndev=[{name="research-repo-tools", extras=["python-tools"]}]\n'
            f'[[package]]\nname="research-repo-tools"\nversion="{version("research-repo-tools")}"\nsource={{registry="https://pypi.org/simple"}}\n'
            '[package.optional-dependencies]\npython-tools=[{name="pytest"}, {name="ruff"}, {name="ty"}]\n'
            + "\n".join(f'[[package]]\nname="{name}"\nversion="{pin}"\nsource={{registry="https://pypi.org/simple"}}\n' for name, pin in self.pins.items())
        )
        (self.root / "uv.lock").write_bytes(self.lock.encode())

    def check(self) -> tuple[int, str]:
        diagnostics = io.StringIO()
        with contextlib.redirect_stderr(diagnostics):
            status = main(["--root", str(self.root), "toolchain", "python-tools-check"])
        return status, diagnostics.getvalue()

    def test_adoption_uses_one_canonical_name_for_each_extra(self) -> None:
        alternate = self.manifest.replace("[python-tools]", "[Python.Tools,python_tools,Another_Extra]")
        python_tools.check_declarations(tomllib.loads(alternate))
        adopted = python_tools.adopt_manifest(alternate)
        assert adopted == self.manifest.replace("[python-tools]", "[another-extra,python-tools]")
        assert python_tools.adopt_manifest(adopted) == adopted

    def test_installed_profile_executes_exact_native_versions_without_changes(self) -> None:
        before = snapshot(self.root)
        assert self.check() == (0, "")
        assert snapshot(self.root) == before
        for name, pin in self.pins.items():
            assert version(name) == pin

    def assert_read_only_rejection(self, file: str, contents: str, expected: str) -> None:
        for name, original in (("pyproject.toml", self.manifest), ("uv.lock", self.lock)):
            (self.root / name).write_bytes((contents if name == file else original).encode())
        before = snapshot(self.root)
        status, diagnostics = self.check()
        assert status == 1
        assert expected in diagnostics
        assert "toolchain adopt --dry-run" in diagnostics
        assert snapshot(self.root) == before

    def test_drift_is_actionable_and_read_only(self, subtests) -> None:
        for file, contents, expected in (
            ("pyproject.toml", self.manifest.replace('"ruff"', '"ruff==0.1"'), "competes"),
            ("pyproject.toml", self.manifest.replace("[python-tools]", ""), "must request"),
            ("pyproject.toml", self.manifest.replace(f"=={version('research-repo-tools')}", "==0.0.1"), "must request"),
            ("uv.lock", self.lock.replace(f'version="{self.pins["ruff"]}"', 'version="0.1"'), "must resolve"),
            ("uv.lock", self.lock.replace(f'version="{version("research-repo-tools")}"', 'version="0.0.1"'), "must resolve research-repo-tools"),
        ):
            with subtests.test(file=file, contents=contents):
                self.assert_read_only_rejection(file, contents, expected)

    def test_malformed_tables_and_lock_records_fail_cleanly_without_changes(self, subtests) -> None:
        for file, contents, expected in (
            ("pyproject.toml", self.manifest + '[tool.uv]\nconstraint-dependencies="ruff"\n', "tool.uv.constraint-dependencies"),
            ("pyproject.toml", self.manifest + "[tool.uv]\nsources=[]\n", "tool.uv.sources"),
            ("pyproject.toml", self.manifest + '[project.optional-dependencies]\ntest="pytest"\n', "project.optional-dependencies.test"),
            ("pyproject.toml", self.manifest.replace('[project]\nname="consumer"', 'project=[]\n[unrelated]\nname="consumer"'), "project"),
            ("pyproject.toml", "dependency-groups=[]\n" + self.manifest.replace("[dependency-groups]", "[unrelated-groups]"), "dependency-groups"),
            ("uv.lock", "package=1\n", "uv.lock package"),
            ("uv.lock", "package=[1]\n", "uv.lock package"),
            ("uv.lock", '[[package]]\nversion="1"\n', "uv.lock package"),
            ("uv.lock", "[[package]]\nname=1\n", "uv.lock package"),
            ("uv.lock", '[[package]]\nname="ruff"\nversion=[]\n', "uv.lock package"),
        ):
            with subtests.test(file=file, contents=contents):
                self.assert_read_only_rejection(file, contents, expected)

    def test_path_drift_cannot_pass_based_only_on_installed_metadata(self) -> None:
        native = subprocess.run

        def run(command, **kwargs):
            if command[1:] == ["--version"]:
                return subprocess.CompletedProcess(command, 0, b"pytest 0.1\n", b"")
            return native(command, **kwargs)

        with substitute("subprocess.run", run):
            status, diagnostics = self.check()
        assert status == 1
        assert "PATH must select pytest" in diagnostics

    def test_orphan_tool_records_do_not_satisfy_the_dev_profile(self, subtests) -> None:
        for before, after in (
            ('extra=["python-tools"]', "extra=[]"),
            ('python-tools=[{name="pytest"}, {name="ruff"}, {name="ty"}]', 'python-tools=[{name="pytest"}, {name="ruff"}]'),
            ('dev=[{name="research-repo-tools", extra=["python-tools"]}]', 'dev=[]\nother=[{name="research-repo-tools", extra=["python-tools"]}]'),
            ('{name="ty"}', '{name="ty", marker="sys_platform == \'unsupported-fixture-platform\'"}'),
        ):
            with subtests.test(edge=before):
                (self.root / "uv.lock").write_bytes(self.lock.replace(before, after).encode())
                files = snapshot(self.root)
                status, diagnostics = self.check()
                assert status == 1
                assert "not reachable from the locked dev profile" in diagnostics
                assert "toolchain adopt --dry-run" in diagnostics
                assert snapshot(self.root) == files

    def test_direct_dev_dependencies_are_reachable_without_an_extra_edge(self) -> None:
        lock = self.lock.replace('extra=["python-tools"]', "extra=[]").replace(
            'dev=[{name="research-repo-tools", extra=[]}]', 'dev=[{name="research-repo-tools"}, {name="pytest"}, {name="ruff"}, {name="ty"}]'
        )
        (self.root / "uv.lock").write_bytes(lock.encode())
        before = snapshot(self.root)
        assert self.check() == (0, "")
        assert snapshot(self.root) == before

    def test_dependency_update_checks_reachability_without_probing_tool_executables(self) -> None:
        native = subprocess.run

        def run(command, **kwargs):
            assert command[1] == "export", "dependency update probed a tool executable or ran a resolver"
            return native(command, **kwargs)

        for locked, expected in ((self.lock, 0), (self.lock.replace('extra=["python-tools"]', "extra=[]"), 1)):
            (self.root / "uv.lock").write_bytes(locked.encode())
            before = snapshot(self.root)
            diagnostics = io.StringIO()
            with substitute("subprocess.run", run), contextlib.redirect_stderr(diagnostics), contextlib.redirect_stdout(io.StringIO()):
                assert main(["--root", str(self.root), "deps", "update-python"]) == expected
            if expected:
                assert "not reachable from the locked dev profile" in diagnostics.getvalue()
            assert snapshot(self.root) == before

    def test_adoption_rejects_malformed_groups_before_resolution(self) -> None:
        (self.root / "pyproject.toml").write_bytes(b"dependency-groups=[]\n[tool.research-repo-tools.toolchain]\ninherit-python-tools=true\n")
        before = snapshot(self.root)
        diagnostics = io.StringIO()
        with substitute("subprocess.run", raises(AssertionError("malformed manifest reached a subprocess"))), contextlib.redirect_stderr(diagnostics):
            status = main(["--root", str(self.root), "toolchain", "adopt", "--dry-run"])
        assert status == 1
        assert "dependency-groups must be a table" in diagnostics.getvalue()
        assert snapshot(self.root) == before

    def test_public_runtime_constraints_and_uv_overrides_remain_owned_by_consumer(self, subtests) -> None:
        for extra in (
            '[tool.uv]\nconstraint-dependencies=["ruff<1"]\n',
            '[tool.uv]\noverride-dependencies=["ty==0.1"]\n',
            '[tool.uv.sources]\npytest={path="custom-pytest"}\n',
            '[project.optional-dependencies]\ntest=["pytest>=8"]\n',
        ):
            with subtests.test(extra=extra):
                (self.root / "pyproject.toml").write_bytes((self.manifest + extra).encode())
                before = snapshot(self.root)
                assert self.check()[0] == 1
                assert before == snapshot(self.root)

    def test_opt_out_leaves_tool_ownership_to_consumer(self) -> None:
        (self.root / "pyproject.toml").write_bytes(self.manifest.replace("inherit-python-tools=true", "inherit-python-tools=false").encode())
        (self.root / "uv.lock").unlink()
        with substitute("subprocess.run", raises(AssertionError("opt-out ran a command"))):
            assert self.check() == (0, "")

    def test_adoption_resolves_and_syncs_real_candidate_before_publication(self) -> None:
        # The install checker supplies a local registry with the tested artifact.
        # Only Git inventory is modeled. Resolution, candidate installation,
        # final environment sync, and CLI tool-version checks run natively.
        import os

        registry = os.environ.get("RRT_TEST_REGISTRY")
        if registry is None:
            pytest.skip("real adoption resolution runs in the installed wheel/sdist checks")
        uv_version = subprocess.run(["uv", "--version"], timeout=60, capture_output=True, check=True, text=True).stdout.split()[1]
        manifest = self.manifest.replace(
            "[tool.research-repo-tools.toolchain]",
            f'[tool.uv]\nrequired-version="=={uv_version}"\npackage=false\nfind-links=[{string_literal(registry)}]\n[tool.research-repo-tools.toolchain]',
        )
        manifest = manifest.replace('"ruff"', '"ruff==0.1.0"')
        manifest = manifest.replace("[tool.research-repo-tools.toolchain]\ninherit-python-tools=true\n", "")
        (self.root / "pyproject.toml").write_bytes(manifest.encode())
        (self.root / ".python-version").write_bytes(b"3.13\n")
        settings = self.root / "settings.toml"
        settings.write_bytes(b"[toolchain]\ninherit-python-tools=true\n")
        command = ["--root", str(self.root), "--config", str(settings), "toolchain", "adopt"]
        (self.root / "uv.lock").unlink()
        native = subprocess.run

        def run(command, **kwargs):
            if command[1:3] == ["--no-pager", "ls-files"]:
                names = (".python-version", "pyproject.toml", "settings.toml", *(["uv.lock"] if (self.root / "uv.lock").exists() else []))
                return subprocess.CompletedProcess(command, 0, b"".join(name.encode() + b"\0" for name in names), b"")
            return native(command, **kwargs)

        before = snapshot(self.root)
        output = io.StringIO()
        with substitute("subprocess.run", run), contextlib.redirect_stdout(output):
            status = main([*command, "--dry-run"])
        assert status == 0
        assert "--- pyproject.toml" in output.getvalue()
        assert "+++ uv.lock" in output.getvalue()
        assert before == snapshot(self.root)
        with substitute("subprocess.run", run), contextlib.redirect_stdout(io.StringIO()):
            assert main([*command, "--apply"]) == 0
        assert (self.root / ".venv/pyvenv.cfg").is_file()
        after = {name: (self.root / name).read_bytes() for name in ("pyproject.toml", ".python-version", "uv.lock")}
        assert b"ruff==0.1.0" not in after["pyproject.toml"]
        assert b'requires-python=">=3.12,>=3.15"' in after["pyproject.toml"]
        assert after[".python-version"] == b"3.15\n"
        with substitute("subprocess.run", run), contextlib.redirect_stdout(io.StringIO()):
            assert main([*command, "--apply"]) == 0
        assert after == {name: (self.root / name).read_bytes() for name in after}
