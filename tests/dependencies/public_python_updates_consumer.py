"""Real uv source-policy and monotonic update contracts for installed consumers."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from itertools import product
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from packaging.version import Version

from research_repo_tools import cli, config, dependencies, python_updates
from research_repo_tools.changelog import template
from research_repo_tools.process import run_command_live
from research_repo_tools.toml_source import string_literal
from tests.doubles import Recorder, attribute, raises, returns, temporary_mapping
from tests.fixture_environment import git_environment, git_mutations_disabled, justfile_with_uv_launcher, uv_environment
from tests.fixtures import commit_fixture_tree, fixture_git_text
from tests.fixtures.wheels import fixture_wheel


def wheel(directory: Path, name: str, version: str, requires: tuple[str, ...] = (), *, requires_python: str = ">=3.15", extras: tuple[str, ...] = ()) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stem = name.replace("-", "_") + "-" + version
    path = directory / (stem + "-py3-none-any.whl")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            stem + ".dist-info/METADATA",
            f"Metadata-Version: 2.3\nName: {name}\nVersion: {version}\nRequires-Python: {requires_python}\n"
            + "".join(f"Provides-Extra: {item}\n" for item in extras)
            + "".join(f"Requires-Dist: {item}\n" for item in requires),
        )
        archive.writestr(stem + ".dist-info/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(stem + ".dist-info/RECORD", "")
    return path


class TestPythonUpdates:
    @pytest.fixture(scope="class", autouse=True)
    @classmethod
    def prepare_class(cls, request):
        # CI may run the suite on system Python even when setup-uv has selected
        # a managed installation directory. Establish the offline prerequisite.
        temporary = tempfile.TemporaryDirectory(prefix="update managed Python ")
        request.addfinalizer(temporary.cleanup)
        work = Path(temporary.name).resolve()
        cls.interpreter_environment = uv_environment(work / "uv-cache")
        # Distinct patch releases allow the nested-launch probe to identify both interpreters.
        versions = ("3.15.1", "3.15.0")
        find = ["uv", "python", "find", "--no-config", "--no-project", "--system", "--managed-python", "--offline"]
        found = [subprocess.run([*find, v], env=cls.interpreter_environment, capture_output=True, text=True, timeout=30) for v in versions]
        if any(result.returncode for result in found):
            cls.interpreter_environment["UV_PYTHON_INSTALL_DIR"] = str(work / "python")
            subprocess.run(
                ["uv", "python", "install", "--no-config", "--no-bin", "--no-registry", *versions],
                env=cls.interpreter_environment,
                capture_output=True,
                text=True,
                check=True,
                timeout=300,
            )
            found = [subprocess.run([*find, v], env=cls.interpreter_environment, capture_output=True, text=True, check=True, timeout=30) for v in versions]
        cls.wrapper_python, cls.scanner_python = (result.stdout.strip() for result in found)

    @pytest.fixture(autouse=True)
    def prepare_python_updates(self, resources):
        self.temporary = tempfile.TemporaryDirectory(prefix="python update café ")
        resources.callback(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.project = self.root / "consumer"
        self.project.mkdir()
        self.wheels = self.root / "wheels"
        wheel(self.wheels, "fixture-tool", "1.0")
        self.env = self.interpreter_environment.copy()
        self.env.update(UV_CACHE_DIR=str(self.root / "cache"), UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never", UV_PYTHON=self.wrapper_python)
        uv_version = self.uv("--version").stdout.split()[1]
        self.manifest = self.project / "pyproject.toml"
        self.manifest.write_text(
            '[project]\nname="consumer"\nversion="0.1"\nrequires-python=">=3.15"\n'
            '[dependency-groups]\ndev=["fixture-tool==1.0", {include-group="tooling"}]\ntooling=["fixture-tool<3"]\n'
            f'[tool.uv]\nrequired-version="=={uv_version}"\nno-index=true\nfind-links=["../wheels"]\n',
            encoding="utf-8",
            newline="\n",
        )
        (self.project / ".python-version").write_text("3.15\n", encoding="utf-8", newline="\n")
        resources.enter_context(temporary_mapping(os.environ, self.env, clear=True))

    def uv(self, *args: str):
        result = subprocess.run(
            ["uv", *args, "--directory", str(self.project), "--project", str(self.project)],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return result

    def preview(self):
        constraints, pins = dependencies.parse_project(self.manifest.read_text(encoding="utf-8"))
        return dependencies.resolve_latest_pins(pins, constraints, self.project, env=self.env)

    def test_preserve_matches_normalized_pin_names(self):
        original = self.manifest.read_bytes()
        with attribute(dependencies, "resolve_latest_pins", raises(AssertionError("preserved pin reached the resolver"))):
            assert dependencies.update_dev_pins(self.manifest, preserve=frozenset({"Fixture_Tool"})) == {}
        assert self.manifest.read_bytes() == original
        assert not (self.project / "uv.lock").exists()

    def test_narrow_update_uses_root_verified_pins_for_configured_nested_manifest(self):
        settings = self.root / "research.toml"
        settings.write_bytes(b'[deps]\npyproject="consumer/pyproject.toml"\n')
        (self.root / "dependency-sources.toml").write_bytes(
            b'schema=1\n[projects.nested]\necosystem="python"\ndirectory="consumer"\n'
            b'[sources.supplier]\nproject="nested"\npackage="fixture-tool"\nversion="1.0"\n'
        )
        original = self.manifest.read_bytes().replace(b'"fixture-tool==1.0"', b'"fixture-tool==1.0", "other-tool==1.0"')
        self.manifest.write_bytes(original)
        wheel(self.wheels, "fixture-tool", "2.0")
        for version in ("1.0", "2.0"):
            wheel(self.wheels, "other-tool", version)
        with redirect_stderr(io.StringIO()) as errors:
            result = cli.main(["--root", str(self.root), "--config", str(settings), "deps", "update-python"])
        assert result == 0, errors.getvalue()
        manifest = tomllib.loads(self.manifest.read_bytes().decode())
        assert manifest["dependency-groups"]["dev"] == ["fixture-tool==1.0", "other-tool==2.0", {"include-group": "tooling"}]

    def exact_git_source(self, resources, directory="."):
        if git_mutations_disabled():
            pytest.skip("disposable Git mutations disabled")
        upstream = self.root / "Git supplier café"
        package = upstream / directory
        tools = ("ruff", "ty", "pytest")
        payload = wheel(package, "fixed-tool", "1.0", tuple(f'{name}==1.0; extra == "tools"' for name in tools), extras=("tools",))
        (package / "pyproject.toml").write_bytes(
            b'[build-system]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["."]\n'
            b'[project]\nname="fixed-tool"\nversion="1.0"\nrequires-python=">=3.15"\n'
            b'[project.optional-dependencies]\ntools=["ruff==1.0","ty==1.0","pytest==1.0"]\n'
        )
        (package / "backend.py").write_text(
            "import pathlib, shutil\n"
            "def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):\n"
            f"    name = {payload.name!r}\n"
            "    shutil.copyfile(name, pathlib.Path(wheel_directory) / name)\n"
            "    return name\n",
            encoding="utf-8",
            newline="\n",
        )
        git_env = git_environment(self.env)
        git = partial(fixture_git_text, upstream, env=git_env)
        git("init", "--quiet", "--template=")
        commit_fixture_tree(upstream, "fixture", env=git_env)
        commit = git("rev-parse", "HEAD")
        (package / "backend.py").write_bytes(b'raise RuntimeError("must not follow the supplier branch")\n')
        git("commit", "--quiet", "--all", "-m", "advance branch")
        assert git("rev-parse", "HEAD") != commit
        # Exercise HTTPS source identity with local, offline Git transport. The
        # URL uv records must remain the declared URL, not the transport rewrite.
        url = "https://example.invalid/fixed-tool.git"
        git_config = self.root / "gitconfig"
        git_config.write_text(f'[url "{upstream.as_uri()}"]\n\tinsteadOf = {url}\n', encoding="utf-8", newline="\n")
        self.env = git_env
        self.env.update(GIT_CONFIG_GLOBAL=str(git_config), GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file")
        # Git fetching is local, but uv's offline mode forbids a first fetch.
        self.env.pop("UV_OFFLINE", None)
        for name in tools:
            for version in ("1.0", "2.0"):
                wheel(self.wheels, name, version)
        wheel(self.wheels, "fixed-tool", "1.0")  # Same-version registry impostor.
        source = self.manifest.read_text(encoding="utf-8").replace('tooling=["fixture-tool<3"]', 'tooling=["fixture-tool<3", "fixed-tool[tools]==1.0"]')
        subdirectory = f',subdirectory="{directory}"' if directory != "." else ""
        source += f'[tool.uv.sources]\nfixed-tool={{git="{url}",rev="{commit}"{subdirectory}}}\n'
        self.manifest.write_text(source, encoding="utf-8", newline="\n")
        resources.enter_context(temporary_mapping(os.environ, self.env, clear=True))
        return url, commit

    def assert_git_identity(self, identity, directory="."):
        url, commit = identity
        location = {} if directory == "." else {"subdirectory": directory}
        manifest = tomllib.loads(self.manifest.read_text(encoding="utf-8"))
        assert manifest["tool"]["uv"]["sources"] == {"fixed-tool": {"git": url, "rev": commit, **location}}
        assert manifest["dependency-groups"]["tooling"] == ["fixture-tool<3", "fixed-tool[tools]==1.0"]
        lock = tomllib.loads((self.project / "uv.lock").read_text(encoding="utf-8"))
        fixed = [package for package in lock["package"] if package["name"] == "fixed-tool"]
        assert len(fixed) == 1
        assert set(fixed[0]["source"]) == {"git"}
        locked = urlsplit(fixed[0]["source"]["git"])
        assert locked._replace(query="", fragment="").geturl() == url
        assert locked.fragment == commit
        assert parse_qs(locked.query, keep_blank_values=True) == {key: [value] for key, value in {"rev": commit, **location}.items()}
        python = self.project / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        result = subprocess.run(
            [str(python), "-I", "-X", "utf8", "-c", "import importlib.metadata as m; print(m.distribution('fixed-tool').read_text('direct_url.json'))"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        assert json.loads(result.stdout) == {"url": url, "vcs_info": {"vcs": "git", "requested_revision": commit, "commit_id": commit}, **location}
        for name in ("ruff", "ty", "pytest"):
            assert self.installed_version(self.project, name) == "1.0"

    def test_exact_git_source_preview_and_update_keep_included_constraints(self, resources):
        identity = self.exact_git_source(resources)
        original = self.manifest.read_bytes()
        assert self.preview() == [dependencies.DevPin("fixture-tool", "1.0")]
        assert self.manifest.read_bytes() == original
        assert not (self.project / "uv.lock").exists()
        assert not (self.project / ".venv").exists()
        assert self.all_projects() == (0, "")
        assert self.manifest.read_bytes() == original
        self.assert_git_identity(identity)
        wheel(self.wheels, "fixture-tool", "2.0")
        wheel(self.wheels, "fixture-tool", "3.0")  # Included-group ceiling stays authoritative.
        assert self.preview() == [dependencies.DevPin("fixture-tool", "2.0")]
        assert self.all_projects() == (0, "")
        assert self.installed_version(self.project, "fixture-tool") == "2.0"
        self.assert_git_identity(identity)

    def aggregate_recipe(self):
        launcher = self.root / "template launcher.py"
        launcher.write_text(
            "import os, sys\n"
            "from research_repo_tools import cli, python_updates\n"
            "args = sys.argv[1:]\n"
            "if 'update-uv' in args and os.environ.get('FIXTURE_HOMEBREW_AHEAD'):\n"
            "    from research_repo_tools import uv_update\n"
            "    from subprocess import CompletedProcess\n"
            "    def installed(program, arguments, **kwargs):\n"
            "        assert arguments == ['--version'], 'unexpected package-manager mutation'\n"
            "        return CompletedProcess(arguments, 0, 'uv ' + os.environ['FIXTURE_HOMEBREW_AHEAD'] + ' (Homebrew)')\n"
            "    uv_update.run_safe_command = installed\n"
            "    sys.exit(cli.main(['deps', 'update-uv']))\n"
            "if 'update-python' in args:\n"
            "    python_updates.toolchain.Runtime.inspect = lambda self: []\n"
            "    python_updates.toolchain.Runtime.project_environment = lambda self: dict(os.environ)\n"
            "    sys.exit(cli.main(args[args.index('research-repo-tools') + 1:]))\n"
            "if 'osv' in args:\n"
            "    import tomllib\n"
            "    from pathlib import Path\n"
            "    assert tomllib.loads(Path('uv.lock').read_text(encoding='utf-8'))['package']\n",
            encoding="utf-8",
            newline="\n",
        )
        justfile = self.project / "justfile"
        justfile.write_text(justfile_with_uv_launcher(template("justfile"), sys.executable, str(launcher)), encoding="utf-8", newline="\n")

    def test_exact_git_source_template_aggregate_keeps_identity(self, resources, subtests):
        identity = self.exact_git_source(resources)
        self.aggregate_recipe()
        for version in ("1.0", "2.0"):
            with subtests.test(version=version):
                wheel(self.wheels, "fixture-tool", version)
                result = subprocess.run(["just", "update"], cwd=self.project, env=self.env, capture_output=True, text=True, check=False, timeout=120)
                assert result.returncode == 0, result.stderr
                assert self.installed_version(self.project, "fixture-tool") == version
                self.assert_git_identity(identity)

    def test_update_preserves_exact_git_subdirectory(self, resources):
        directory = "packages/fixed-tool"
        identity = self.exact_git_source(resources, directory)
        wheel(self.wheels, "fixture-tool", "2.0")
        assert self.all_projects() == (0, "")
        assert self.installed_version(self.project, "fixture-tool") == "2.0"
        self.assert_git_identity(identity, directory)

    def test_exact_git_source_survives_failed_resolution_and_multi_project_sync_recovery(self, resources):
        identity = self.exact_git_source(resources)
        scanner = self.independent_project()
        paths = [project / name for project in (self.project, scanner) for name in ("pyproject.toml", "uv.lock")]
        original = {path: path.read_bytes() for path in paths}
        wheel(self.wheels, "fixture-tool", "2.0", ("unavailable-library==1",))
        # A bad newer candidate can correctly leave the compatible 1.0 pin in
        # place. Make the retained include closure itself unsatisfiable instead.
        self.manifest.write_text(
            self.manifest.read_text(encoding="utf-8").replace('"fixture-tool<3"', '"fixture-tool<3", "unavailable-library==1"'),
            encoding="utf-8",
            newline="\n",
        )
        failed_inputs = {path: path.read_bytes() for path in paths}
        failures = []
        native_run = dependencies.run_safe_command

        def capture_failure(*args, **kwargs):
            try:
                return native_run(*args, **kwargs)
            except subprocess.CalledProcessError as error:
                failures.append(error)
                raise

        with attribute(dependencies, "run_safe_command", capture_failure):
            code, diagnostic = self.all_projects()
        assert code == 1
        assert "command failed with exit status 1" in diagnostic
        assert len(failures) == 1
        # Dependency CLI diagnostics are deliberately capped at 400 characters;
        # inspect native stderr to prove the failure's cause with long paths.
        assert "unavailable-library" in failures[0].stderr
        assert {path: path.read_bytes() for path in paths} == failed_inputs
        self.manifest.write_bytes(original[self.manifest])
        self.assert_git_identity(identity)
        (self.wheels / "fixture_tool-2.0-py3-none-any.whl").unlink()
        wheel(self.wheels, "fixture-tool", "2.1")
        wheel(self.wheels, "fixture-library", "2.0")
        injected = False

        def sync_then_fail(command, args, **kwargs):
            nonlocal injected
            result = run_command_live(command, args, **kwargs)
            if args[0] == "sync" and kwargs["cwd"] == scanner and not injected:
                injected = True
                raise subprocess.CalledProcessError(23, [command, *args], stderr="injected Git-source synchronization failure")
            return result

        with attribute(python_updates, "run_command_live", sync_then_fail):
            code, diagnostic = self.all_projects()
        assert code == 1
        assert injected
        assert "command failed with exit status 23" in diagnostic
        assert {path: path.read_bytes() for path in paths} == original
        assert self.installed_version(self.project, "fixture-tool") == "1.0"
        assert self.installed_version(scanner, "fixture-library") == "1.0"
        self.assert_git_identity(identity)
        assert self.all_projects() == (0, "")
        self.assert_git_identity(identity)

    def test_floating_git_source_cli_rejects_even_without_upgrade_targets(self):
        source = self.manifest.read_text(encoding="utf-8").replace('"fixture-tool==1.0"', '"fixed-tool==1.0"')
        source += '[tool.uv.sources]\nfixed-tool={git="https://example.invalid/fixed-tool.git",rev="main"}\n'
        self.manifest.write_text(source, encoding="utf-8", newline="\n")
        original = self.manifest.read_bytes()
        errors = io.StringIO()
        with redirect_stderr(errors), redirect_stdout(io.StringIO()):
            result = cli.main(["--root", str(self.project), "deps", "update-python"])
        assert result == 1
        assert "full lowercase 40-character commit" in errors.getvalue()
        assert self.manifest.read_bytes() == original
        assert not (self.project / "uv.lock").exists()
        assert not (self.project / ".venv").exists()

    def test_override_policy_keeps_new_tool_compatible_and_preview_read_only(self):
        wheel(self.wheels, "fixture-tool", "2.0", ("fixture-lib==1.0",))
        wheel(self.wheels, "fixture-lib", "2.0")
        with self.manifest.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write('override-dependencies=["fixture-lib==2.0"]\nconstraint-dependencies=["fixture-tool<3"]\n')
        before = self.manifest.read_bytes()
        assert self.preview() == [dependencies.DevPin("fixture-tool", "2.0")]
        assert self.manifest.read_bytes() == before
        assert not (self.project / "uv.lock").exists()
        assert not (self.project / ".venv").exists()
        assert dependencies.update_dev_pins(self.manifest, env=self.env) == {"fixture-tool": ("1.0", "2.0")}
        self.uv("sync", "--locked", "--group", "dev")
        locked = tomllib.loads((self.project / "uv.lock").read_text(encoding="utf-8"))
        assert ("fixture-lib", "2.0") in [(p["name"], p["version"]) for p in locked["package"]]

    def test_explicit_marker_split_indexes_preserve_runtime_sources(self):
        wheel(self.wheels, "fixture-tool", "2.0")
        # A higher dev-tool version in explicit runtime indexes must stay isolated.
        for index in ("cpu", "cuda"):
            directory = self.root / index
            for name, version in (("fixture-runtime", "2.15.0"), ("fixture-tool", "2.9")):
                package = directory / name
                path = wheel(package, name, version)
                (package / "index.html").write_text(f'<a href="{path.name}">{path.name}</a>\n', encoding="utf-8", newline="\n")
        source = self.manifest.read_text(encoding="utf-8").replace("[dependency-groups]", 'dependencies=["fixture-runtime==2.15.0"]\n[dependency-groups]')
        source = source.replace("no-index=true\n", "")
        source += (
            "[tool.uv.sources]\nfixture-runtime=["
            '{index="cpu", marker="sys_platform == \'darwin\'"},'
            '{index="cuda", marker="sys_platform != \'darwin\'"}]\n'
            + "".join(f'[[tool.uv.index]]\nname="{name}"\nurl={json.dumps((self.root / name).as_uri())}\nexplicit=true\n' for name in ("cpu", "cuda"))
        )
        self.manifest.write_text(source, encoding="utf-8", newline="\n")
        self.uv("lock")  # The original policy already supports ordinary resolution.
        before = self.manifest.read_bytes(), (self.project / "uv.lock").read_bytes()
        assert self.preview() == [dependencies.DevPin("fixture-tool", "2.0")]
        assert (self.manifest.read_bytes(), (self.project / "uv.lock").read_bytes()) == before
        assert dependencies.update_dev_pins(self.manifest, env=self.env) == {"fixture-tool": ("1.0", "2.0")}
        self.uv("sync", "--locked", "--group", "dev")
        after = tomllib.loads(self.manifest.read_text(encoding="utf-8"))
        assert after["tool"]["uv"] == tomllib.loads(source)["tool"]["uv"]
        lock = tomllib.loads((self.project / "uv.lock").read_text(encoding="utf-8"))
        runtime = [p for p in lock["package"] if p["name"] == "fixture-runtime"]
        assert len(runtime) == 2
        assert {p["version"] for p in runtime} == {"2.15.0"}
        assert all(p["resolution-markers"] for p in runtime)

    def test_older_satisfiable_candidate_fails_without_writes(self):
        self.manifest.write_text(self.manifest.read_text(encoding="utf-8").replace("fixture-tool==1.0", "fixture-tool==2.0"), encoding="utf-8", newline="\n")
        before = self.manifest.read_bytes()
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            dependencies.update_dev_pins(self.manifest, env=self.env)
        assert self.manifest.read_bytes() == before
        assert not (self.project / "uv.lock").exists()

    def test_absolute_artifact_source_is_retained_while_registry_tools_upgrade(self):
        artifact = wheel(self.wheels, "fixed-tool", "1.0")
        wheel(self.wheels, "fixed-tool", "2.0")
        wheel(self.wheels, "fixture-tool", "2.0")
        source = self.manifest.read_text(encoding="utf-8").replace("dev=[", 'dev=["fixed-tool==1.0",')
        source += "[tool.uv.sources]\nfixed-tool={path=" + string_literal(str(artifact)) + "}\n"
        self.manifest.write_text(source, encoding="utf-8", newline="\n")
        assert self.preview() == [dependencies.DevPin("fixture-tool", "2.0")]
        assert dependencies.update_dev_pins(self.manifest, env=self.env) == {"fixture-tool": ("1.0", "2.0")}
        updated = tomllib.loads(self.manifest.read_text(encoding="utf-8"))
        assert updated["dependency-groups"]["dev"][0] == "fixed-tool==1.0"
        assert updated["tool"]["uv"]["sources"] == {"fixed-tool": {"path": str(artifact)}}
        self.uv("sync", "--locked", "--group", "dev")
        assert self.installed_version(self.project, "fixed-tool") == "1.0"

    def test_invalid_lock_schema_fails_before_resolution_and_preserves_inputs(self, subtests):
        lock = self.project / "uv.lock"
        original = self.manifest.read_bytes()
        for schema in ("true", "1.0"):
            with subtests.test(schema=schema):
                payload = (f'version={schema}\n[[package]]\nname="fixture-tool"\nversion="1.0"\nsource={{registry="https://example.invalid"}}\n').encode(
                    "utf-8"
                )
                lock.write_bytes(payload)
                with attribute(dependencies, "resolve_latest_pins", raises(AssertionError("invalid lock reached resolution"))):
                    with pytest.raises(ValueError, match="valid version 1 uv.lock"):
                        dependencies.update_dev_pins(self.manifest, env=self.env)
                assert self.manifest.read_bytes() == original
                assert lock.read_bytes() == payload
                assert not (self.project / ".venv").exists()

    def test_transitive_downgrade_restores_manifest_and_lock(self):
        wheel(self.wheels, "fixture-lib", "2.0")
        wheel(self.wheels, "fixture-lib", "1.0")
        wheel(self.wheels, "fixture-tool", "1.0", ("fixture-lib==2.0",))
        self.uv("lock")
        before = self.manifest.read_bytes(), (self.project / "uv.lock").read_bytes()
        wheel(self.wheels, "fixture-tool", "2.0", ("fixture-lib==1.0",))
        with pytest.raises(ValueError, match="fixture-lib 2.0 -> 1.0"):
            dependencies.update_dev_pins(self.manifest, env=self.env)
        assert (self.manifest.read_bytes(), (self.project / "uv.lock").read_bytes()) == before
        assert not (self.project / ".venv").exists()

    def independent_project(self):
        scanner = self.project / "tooling/scanner"
        scanner.mkdir(parents=True)
        (scanner / "pyproject.toml").write_text(
            '[project]\nname="scanner"\nversion="0.1"\nrequires-python=">=3.15"\ndependencies=["fixture-library>=1"]\n'
            '[tool.uv]\nno-index=true\nfind-links=["../../../wheels"]\n',
            encoding="utf-8",
            newline="\n",
        )
        with self.manifest.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write('[tool.research-repo-tools.deps]\npython-projects=["tooling/scanner"]\n')
        wheel(self.wheels, "fixture-library", "1.0")
        self.uv("sync", "--group", "dev")
        result = subprocess.run(["uv", "sync", "--project", str(scanner)], env=self.env, capture_output=True, text=True, check=False, timeout=60)
        assert result.returncode == 0, result.stderr
        return scanner

    def all_projects(self):
        output, errors = io.StringIO(), io.StringIO()
        # Tool discovery is independent of resolution. Use the real uv lock and
        # sync processes, with no external managed Rust tools needed by wheels.
        with (
            attribute(python_updates.toolchain.Runtime, "inspect", returns([])),
            attribute(python_updates.toolchain.Runtime, "project_environment", returns(self.env)),
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            result = cli.main(["--root", str(self.project), "deps", "update-python", "--all-projects"])
        return result, errors.getvalue()

    def installed_version(self, project: Path, name: str) -> str:
        python = project / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        result = subprocess.run(
            [str(python), "-I", "-X", "utf8", "-c", "import importlib.metadata,sys; print(importlib.metadata.version(sys.argv[1]))", name],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return result.stdout.strip()

    def rust_supplier_wheel(self) -> bytes:
        pin = b'[toolchain]\nchannel="1.98.1"\n'
        (self.wheels / "research_repo_tools-1.2.3-py3-none-any.whl").write_bytes(
            fixture_wheel("research-repo-tools", "1.2.3", "py3-none-any", resources={"rust-toolchain.toml": pin})
        )
        return pin

    def test_workspace_rejects_moving_git_sources_before_resolution(self, subtests) -> None:
        member = self.project / "member/pyproject.toml"
        member.parent.mkdir()
        member.write_bytes(b'[project]\nname="member"\nversion="1.0"\nrequires-python=">=3.15"\n')
        self.manifest.write_bytes(
            self.manifest.read_bytes() + b'[tool.uv.workspace]\nmembers=["member"]\n[tool.research-repo-tools.toolchain]\ninherit-rust=true\n'
        )
        secret = "example-placeholder"
        cases = (
            ('[tool.uv.sources]\nfixture-tool={git="https://example.invalid/fixed.git",rev="main"}', "tool.uv.sources.fixture-tool"),
            ('[project.optional-dependencies]\ncheck=["fixture-tool @ git+https://example.invalid/fixed.git@main"]', "project.optional-dependencies.check"),
            ('[build-system]\nrequires=["fixture-tool @ https://example.invalid/fixed.GIT/unused/%2e%2e"]', "build-system.requires"),
            (
                f'[[tool.uv.dependency-metadata]]\nname="extension"\nrequires-dist=["fixture-tool @ git+https://example.invalid/fixed#subdirectory=@{"a" * 40}"]',
                "dependency-metadata[0].requires-dist",
            ),
            (
                f'[tool.uv.extra-build-dependencies]\nextension=[{{requirement="fixture-tool @ git+https://user:{secret}@example.invalid/fixed@{"a" * 40}"}}]',
                "extra-build-dependencies.extension",
            ),
        )
        for target, (source, diagnostic) in product((self.manifest, member), cases):
            with subtests.test(target=target, field=diagnostic):
                original = target.read_bytes()
                candidate = original + (source + "\n").encode()
                target.write_bytes(candidate)
                with attribute(python_updates, "run_command_live", raises(AssertionError("started uv"))):
                    result, errors = self.all_projects()
                assert result == 1
                assert f"{target.relative_to(self.project).as_posix()}:" in errors
                assert diagnostic in errors
                assert ("HTTPS repository URL" if secret in source else "full lowercase 40-character commit") in errors
                assert secret not in errors
                assert target.read_bytes() == candidate
                assert not (self.project / "uv.lock").exists()
                assert not (self.project / ".venv").exists()
                target.write_bytes(original)

    def test_workspace_update_keeps_direct_git_requirement_at_exact_commit(self, resources):
        original = self.manifest.read_bytes()
        url, commit = self.exact_git_source(resources)
        self.manifest.write_bytes(original + b'[tool.uv.workspace]\nmembers=["member"]\n')
        member = self.project / "member/pyproject.toml"
        member.parent.mkdir()
        declaration = f'[project]\nname="member"\nversion="1.0"\nrequires-python=">=3.15"\ndependencies=["fixed-tool @ git+{url}@{commit}"]\n'.encode()
        member.write_bytes(declaration)
        result, errors = self.all_projects()
        assert result == 0, errors
        assert member.read_bytes() == declaration
        lock = tomllib.loads((self.project / "uv.lock").read_text(encoding="utf-8"))
        assert [p["source"] for p in lock["package"] if p["name"] == "fixed-tool"] == [{"git": f"{url}?rev={commit}#{commit}"}]

    def test_library_update_observes_the_nearest_configuration_without_an_explicit_root(self):
        project = self.project / "independent"
        project.mkdir()
        manifest = project / "pyproject.toml"
        original = b'[project]\nname="nested"\nversion="1"\nrequires-python=">=3.15"\n[dependency-groups]\ndev=["example>=1"]\n'
        manifest.write_bytes(original)
        (self.project / "uv.toml").write_bytes(b'override-dependencies=["example @ https://example.invalid/example.whl"]\n')
        with attribute(dependencies, "run_safe_command", raises(AssertionError("unexpected uv invocation"))):
            with pytest.raises(ValueError, match=r"uv\.toml: tool\.uv\.override-dependencies: example: Python pin updates do not support direct"):
                dependencies.update_dev_pins(manifest)
            assert manifest.read_bytes() == original
            (project / "uv.toml").write_bytes(b"")
            assert dependencies.update_dev_pins(manifest) == {}
        assert manifest.read_bytes() == original
        assert not (project / "uv.lock").exists()

    def test_update_checks_direct_sources_in_uv_configuration_before_resolution(self, subtests):
        with self.manifest.open("ab") as stream:
            stream.write(b"[tool.uv.workspace]\nmembers=[]\n")
        path = self.project / "uv.toml"
        for requirement in ("git+https://example.invalid/repository@release", "${FIXTURE_SOURCE}"):
            with subtests.test(requirement=requirement):
                declaration = f'[[dependency-metadata]]\nname="extension"\nrequires-dist=["backend @ {requirement}"]\n'.encode()
                path.write_bytes(declaration)
                with attribute(python_updates.dependencies, "update_project_groups", raises(AssertionError("started resolution"))):
                    result, error = self.all_projects()
                assert result == 1
                assert "uv.toml:" in error
                assert "dependency-metadata[0].requires-dist: backend" in error
                assert path.read_bytes() == declaration
                assert not (self.project / "uv.lock").exists()

    def test_workspace_dev_supplier_with_conflicting_tooling_group(self) -> None:
        pin = self.rust_supplier_wheel()
        original = self.manifest.read_bytes().replace(b'{include-group="tooling"}', b'"research-repo-tools==1.2.3"')
        self.manifest.write_bytes(
            original
            + b'conflicts=[[{group="dev"},{group="tooling"}]]\n[tool.uv.workspace]\nmembers=[]\n[tool.research-repo-tools.toolchain]\ninherit-rust=true\n'
        )
        rust = self.project / "rust-toolchain.toml"
        rust.write_bytes(pin.replace(b"1.98.1", b"1.98.0"))
        with attribute(python_updates.toolchain.Runtime, "sync", returns(None)):
            result, errors = self.all_projects()
        assert result == 0, errors
        assert rust.read_bytes() == pin
        assert self.installed_version(self.project, "fixture-tool") == "1.0"
        # Both optional groups supply the channel, but only z-compiler is compatible with dev.
        alternative = (
            self.manifest.read_bytes()
            .replace(b', "research-repo-tools==1.2.3"', b"")
            .replace(b'tooling=["fixture-tool<3"]', b'tooling=["research-repo-tools==1.2.3"]\nz-compiler=["research-repo-tools==1.2.3"]')
        )
        self.manifest.write_bytes(alternative)
        assert tomllib.loads(alternative.decode())["dependency-groups"]["dev"] == ["fixture-tool==1.0"]
        rust.write_bytes(pin.replace(b"1.98.1", b"1.98.0"))
        with attribute(python_updates.toolchain.Runtime, "sync", returns(None)):
            result, errors = self.all_projects()
        assert result == 0, errors
        assert rust.read_bytes() == pin

    def _aligned_rust_project(self) -> bytes:
        pin = self.rust_supplier_wheel()
        manifest = self.manifest.read_bytes().replace(b'tooling=["fixture-tool<3"]', b'tooling=["research-repo-tools==1.2.3"]')
        self.manifest.write_bytes(
            manifest + b'[tool.research-repo-tools.toolchain]\ninherit-rust=true\ninherit-rust-msrv=true\nrust-msrv-projects=["diagnostic"]\n'
        )
        (self.project / "dependency-sources.toml").write_bytes(b'schema=1\n[projects.diagnostic]\necosystem="cargo"\ndirectory="diagnostics"\n')
        (self.project / "diagnostics").mkdir()
        (self.project / "rust-toolchain.toml").write_bytes(pin)
        for name in ("Cargo.toml", "diagnostics/Cargo.toml"):
            (self.project / name).write_bytes(b"[package]\nrust-version='1.98.1'\n[workspace]\n")
        return pin

    def test_secondary_minimum_can_catch_up_without_reinstalling_rust(self):
        pin = self._aligned_rust_project()
        cargo = self.project / "Cargo.toml"
        original = cargo.read_bytes()
        helper = self.project / "diagnostics/Cargo.toml"
        helper.write_bytes(b"[package]\r\nrust-version='1.78' # minimum\r\n[workspace]\r\n")
        with attribute(python_updates.toolchain.Runtime, "sync", lambda _: pytest.fail("compiler is already current")):
            result, errors = self.all_projects()
        assert result == 0, errors
        assert helper.read_bytes() == b"[package]\r\nrust-version='1.98.1' # minimum\r\n[workspace]\r\n"
        assert cargo.read_bytes() == original
        assert (self.project / "rust-toolchain.toml").read_bytes() == pin

    @pytest.mark.parametrize("edit", [None, "diagnostics/Cargo.toml", "diagnostics/.clippy.toml", "rust-toolchain.toml"])
    def test_aligned_rust_inputs_are_rechecked_after_sync(self, edit):
        pin = self._aligned_rust_project()
        edits = {
            "diagnostics/Cargo.toml": b"[package]\nrust-version='1.78'\n[workspace]\n",
            "diagnostics/.clippy.toml": b"msrv='1.78'\n",
            "rust-toolchain.toml": pin.replace(b"1.98.1", b"1.97.0"),
        }

        def sync_then_edit(command, args, **kwargs):
            result = run_command_live(command, args, **kwargs)
            if args[0] == "sync" and edit is not None:
                (self.project / edit).write_bytes(edits[edit])
            return result

        with attribute(python_updates, "run_command_live", sync_then_edit):
            result, errors = self.all_projects()
        if edit is None:
            assert result == 0, errors
            assert (self.project / "rust-toolchain.toml").read_bytes() == pin
        else:
            assert result == 1
            assert "file changed before publication" in errors and str(self.project / edit) in errors
            assert (self.project / edit).read_bytes() == edits[edit]
            assert not (self.project / "uv.lock").exists()

    @pytest.mark.parametrize(
        "failure",
        [
            "cargo-edit",
            "new-clippy",
            "read-error",
            "late-cargo-edit",
            "late-directory",
            "late-member-edit",
            "late-root-edit",
            "late-incompatible-edit",
            "uv-sync-write",
        ],
    )
    def test_rejected_rust_adoption_restores_only_its_own_writes(self, failure):
        pin = self.rust_supplier_wheel()
        wheel(self.wheels, "fixture-tool", "2.0")
        declaration = self.manifest.read_bytes().replace(b'{include-group="tooling"}', b'"research-repo-tools==1.2.3"')
        self.manifest.write_bytes(
            declaration + b'[tool.uv.workspace]\nmembers=["member"]\n[tool.research-repo-tools.toolchain]\ninherit-rust=true\ninherit-rust-msrv=true\n'
            b'rust-msrv-projects=["diagnostic"]\n'
        )
        (self.project / "dependency-sources.toml").write_bytes(b'schema=1\n[projects.diagnostic]\necosystem="cargo"\ndirectory="diagnostics"\n')
        helper = self.project / "diagnostics/Cargo.toml"
        helper.parent.mkdir()
        helper.write_bytes(b"[package]\nrust-version='1.78' # minimum\n[workspace]\n")
        member = self.project / "member/pyproject.toml"
        member.parent.mkdir()
        member.write_bytes(b'[project]\nname="member"\nversion="1"\nrequires-python=">=3.15"\n')
        rust = self.project / "rust-toolchain.toml"
        rust.write_bytes(pin.replace(b"1.98.1", b"1.98.0"))
        cargo = self.project / "Cargo.toml"
        cargo.write_bytes(b'[package]\nname="consumer"\nversion="1.0.0"\nrust-version="1.78"\n')
        lock = self.project / "uv.lock"
        existing_environment = failure == "late-incompatible-edit"
        if existing_environment:
            self.uv("sync", "--group", "dev")
        original_lock = lock.read_bytes() if existing_environment else None
        original = {path: path.read_bytes() for path in (self.manifest, member, rust, cargo, helper)}
        cargo_edit = original[cargo] + b"# concurrent edit\n"
        member_edit = original[member] + b"# independent member edit\r\n"
        incompatible_edit = original[member] + b'dependencies=["new-requirement==1"]\n'
        updated_root = original[self.manifest].replace(b"fixture-tool==1.0", b"fixture-tool==2.0")
        root_edit = updated_root + b"# independent root edit\r\n"
        read = Path.read_bytes
        publish = python_updates.files.replace_many
        clippy = helper.with_name(".clippy.toml")

        def edit_during_sync():
            if failure == "cargo-edit":
                cargo.write_bytes(cargo_edit)
            elif failure == "new-clippy":
                assert not clippy.exists()
                clippy.write_bytes(b"msrv='1.78'\n")

        def read_manifest(path):
            if failure in {"read-error", "late-cargo-edit"} and path == member and read(cargo) != original[cargo]:
                raise OSError("workspace verification interrupted after Cargo publication")
            return read(path)

        def publish_then_edit(updates, **kwargs):
            publish(updates, **kwargs)
            if cargo in updates and rust in updates:
                assert read(self.manifest) == updated_root != original[self.manifest]
                assert read(helper) == original[helper].replace(b"1.78", b"1.98.1")
                if failure == "late-cargo-edit":
                    assert read(cargo) != original[cargo]
                    cargo.write_bytes(cargo_edit)
                elif failure == "late-directory":
                    helper.unlink()
                    helper.mkdir()
                    (helper / "local").write_bytes(b"preserve me")
                    member.write_bytes(member_edit)
                elif failure == "late-member-edit":
                    member.write_bytes(member_edit)
                elif failure == "late-root-edit":
                    self.manifest.write_bytes(root_edit)
                elif existing_environment:
                    member.write_bytes(incompatible_edit)

        def uv_command(command, args, **kwargs):
            result = run_command_live(command, args, **kwargs)
            if failure == "uv-sync-write" and args[0] == "sync":
                # Simulate a manifest write by uv before it returns control to the updater.
                member.write_bytes(original[member] + b"# written by the sync command\n")
            return result

        with (
            attribute(python_updates.toolchain.Runtime, "sync", staticmethod(edit_during_sync)),
            attribute(python_updates.files, "replace_many", publish_then_edit),
            attribute(python_updates, "run_command_live", uv_command),
            attribute(Path, "read_bytes", read_manifest),
        ):
            result, errors = self.all_projects()
        assert result == 1
        diagnostic = {
            "cargo-edit": "changed before publication",
            "new-clippy": "changed before publication",
            "read-error": "workspace verification interrupted after Cargo publication",
            "late-cargo-edit": "workspace verification interrupted after Cargo publication",
        }
        assert diagnostic.get(failure, "workspace manifest changed during supplier update") in errors
        if failure == "late-cargo-edit":
            assert "file changed before publication" in errors
            assert str(cargo) in errors
        if failure == "new-clippy":
            assert str(clippy) in errors
            assert clippy.read_bytes() == b"msrv='1.78'\n"
        retained = {
            "cargo-edit": {cargo: cargo_edit},
            "late-cargo-edit": {cargo: cargo_edit},
            "late-incompatible-edit": {member: incompatible_edit},
            "late-member-edit": {member: member_edit},
            "late-root-edit": {self.manifest: root_edit},
        }
        expected = original | retained.get(failure, {})
        if failure == "late-directory":
            assert "file changed before rollback" in errors and str(helper) in errors
            assert helper.is_dir() and (helper / "local").read_bytes() == b"preserve me"
            del expected[helper]
            expected[member] = member_edit
        assert {path: path.read_bytes() for path in expected} == expected
        assert (lock.read_bytes() if lock.exists() else None) == original_lock
        assert (self.project / ".venv").exists() == existing_environment
        if existing_environment:
            assert "failed to restore Python environment" in errors
            assert str(self.project / ".venv") in errors

    def test_workspace_editable_supplier_uses_its_own_channel(self) -> None:
        supplier = self.project / "editable supplier"
        source = supplier / "src/research_repo_tools"
        source.mkdir(parents=True)
        (source / "__init__.py").write_bytes(b'raise AssertionError("supplier must not be imported")\n')
        pin = b'[toolchain]\nchannel="1.98.1"\n'
        (supplier / "rust-toolchain.toml").write_bytes(pin)
        (supplier / "pyproject.toml").write_bytes(
            b'[project]\nname="research-repo-tools"\nversion="1.2.3"\nrequires-python=">=3.15"\n'
            b'[build-system]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["."]\n'
        )
        payload = wheel(supplier, "research-repo-tools", "1.2.3")
        with zipfile.ZipFile(payload, "a") as archive:
            archive.writestr("supplier.pth", str(source.parent) + "\n")
        (supplier / "backend.py").write_bytes(
            b"from pathlib import Path\nfrom shutil import copyfile\n"
            b"def build_editable(wheel_directory, config_settings=None, metadata_directory=None):\n"
            b'    wheel = next(Path(__file__).parent.glob("*.whl"))\n    copyfile(wheel, Path(wheel_directory) / wheel.name)\n    return wheel.name\n'
        )
        self.manifest.write_bytes(
            self.manifest.read_bytes().replace(b'tooling=["fixture-tool<3"]', b'tooling=["research-repo-tools==1.2.3"]')
            + b'[tool.uv.workspace]\nmembers=["editable supplier"]\n[tool.uv.sources]\nresearch-repo-tools={workspace=true}\n'
            b"[tool.research-repo-tools.toolchain]\ninherit-rust=true\n"
        )
        rust = self.project / "rust-toolchain.toml"
        rust.write_bytes(pin.replace(b"1.98.1", b"1.98.0"))
        with attribute(python_updates.toolchain.Runtime, "sync", returns(None)):
            result, errors = self.all_projects()
        assert result == 0, errors
        assert rust.read_bytes() == pin
        assert self.installed_version(self.project, "research-repo-tools") == "1.2.3"

    def test_member_only_rust_supplier_syncs_with_root_dev_dependencies(self, subtests) -> None:
        pin = self.rust_supplier_wheel()
        rust = self.project / "rust-toolchain.toml"
        self.manifest.write_bytes(
            self.manifest.read_bytes() + b'[tool.uv.workspace]\nmembers=["members/*"]\n[tool.research-repo-tools.toolchain]\ninherit-rust=true\n'
        )
        member = self.project / "members/supplier/pyproject.toml"
        member.parent.mkdir(parents=True)
        unmanaged = self.project / "members/ignored/pyproject.toml"
        unmanaged.parent.mkdir()
        unmanaged_bytes = b"[tool.uv]\nmanaged=false\n"
        unmanaged.write_bytes(unmanaged_bytes)
        other = self.project / "members/other/pyproject.toml"
        other.parent.mkdir()
        wheel(self.wheels, "unrelated", "1.0")
        other.write_bytes(b'[project]\nname="other"\nversion="0.1"\nrequires-python=">=3.15"\ndependencies=["unrelated==1.0"]\n')
        for declaration in (
            b'dependencies=["research-repo-tools==1.2.3"]',
            b'[dependency-groups]\ncompiler=["research-repo-tools==1.2.3"]',
            b'[dependency-groups]\ndev=["research-repo-tools==1.2.3"]',
            b'[project.optional-dependencies]\ncompiler=["research-repo-tools==1.2.3"]',
        ):
            with subtests.test(declaration=declaration):
                member.write_bytes(b'[project]\nname="supplier"\nversion="0.1"\nrequires-python=">=3.15"\n' + declaration + b"\n")
                rust.write_bytes(pin.replace(b"1.98.1", b"1.98.0"))
                self.uv("lock")
                with attribute(python_updates.toolchain.Runtime, "sync", returns(None)):
                    result, errors = self.all_projects()
                assert result == 0, errors
                assert rust.read_bytes() == pin
                installed = json.loads(self.uv("pip", "list", "--python", str(self.project / ".venv"), "--format", "json").stdout)
                versions = {package["name"]: package["version"] for package in installed}
                assert versions["research-repo-tools"] == "1.2.3"
                assert versions["fixture-tool"] == "1.0"
                assert "unrelated" not in versions
                assert unmanaged.read_bytes() == unmanaged_bytes

    def test_plain_workspace_rust_update_advances_dev_pins_with_member_constraints(self) -> None:
        root = self.project
        for version in ("1.0", "2.0", "3.0"):
            wheel(self.wheels, "sample-tool", version)
        pin = self.rust_supplier_wheel()
        member = root / "member/pyproject.toml"
        member.parent.mkdir()
        member_bytes = b'[project]\nname="member"\nversion="0.1"\nrequires-python=">=3.15"\ndependencies=["sample-tool<3"]\n[tool.uv]\npackage=false\n'
        member.write_bytes(member_bytes)
        version = self.uv("--version").stdout.split()[1]
        manifest = root / "pyproject.toml"
        manifest.write_bytes(
            (
                '[project]\nname="consumer"\nversion="0.1"\nrequires-python=">=3.15"\n'
                '[dependency-groups]\ndev=["sample-tool==1.0"]\ntooling=["research-repo-tools==1.2.3"]\n'
                f'[tool.uv]\npackage=false\nno-index=true\nfind-links=["../wheels"]\nrequired-version="=={version}"\n[tool.uv.workspace]\nmembers=["member"]\n'
                "[tool.research-repo-tools.toolchain]\ninherit-rust=true\n"
            ).encode()
        )
        rust = root / "rust-toolchain.toml"
        rust.write_bytes(pin.replace(b"1.98.1", b"1.98.0"))
        self.uv("lock")
        self.uv("venv", ".venv")
        lock = root / "uv.lock"
        original = {path: path.read_bytes() for path in (manifest, member, lock, rust)}
        command = ["--root", str(root), "deps", "update-python", "--all-projects"]

        def interrupted(_output, _pins):
            assert tomllib.loads(manifest.read_text(encoding="utf-8"))["dependency-groups"]["dev"] == ["sample-tool>=1.0"]
            assert lock.read_bytes() != original[lock]
            raise ValueError("interrupted workspace selection")

        with (
            attribute(python_updates.toolchain.Runtime, "inspect", returns(())),
            attribute(python_updates.toolchain.Runtime, "sync", returns(None)),
            attribute(python_updates.toolchain.Runtime, "project_environment", returns(self.env)),
        ):
            with attribute(python_updates.dependencies, "parse_resolution", interrupted), redirect_stderr(io.StringIO()) as errors:
                assert cli.main(command) == 1
                assert "interrupted workspace selection" in errors.getvalue()
            assert {path: path.read_bytes() for path in original} == original
            with redirect_stderr(io.StringIO()) as errors:
                assert cli.main(command) == 0, errors.getvalue()
            updated = {path: path.read_bytes() for path in original}
            assert cli.main(command) == 0
            assert {path: path.read_bytes() for path in original} == updated
        assert tomllib.loads(manifest.read_text(encoding="utf-8"))["dependency-groups"]["dev"] == ["sample-tool==2.0"]
        locked = tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
        assert [pkg["version"] for pkg in locked if pkg["name"] == "sample-tool"] == ["2.0"]
        assert self.installed_version(root, "sample-tool") == "2.0"
        assert self.installed_version(root, "research-repo-tools") == "1.2.3"
        assert rust.read_bytes() == pin
        assert member.read_bytes() == member_bytes

    def test_aggregate_reports_build_constraint_and_preserves_its_artifact_hash(self):
        uv_version = Version(self.uv("--version").stdout.split()[1])
        artifact = self.wheels / "fixture_tool-1.0-py3-none-any.whl"
        digest = "sha256:" + hashlib.sha256(artifact.read_bytes()).hexdigest()
        constraint = (
            f'build-constraint-dependencies=[{{requirement="fixture-tool==1.0", hashes=["{digest}"]}}]\n'
            'extra-build-dependencies={extension=["fixture-tool==1.0"]}\n'
        ).encode()
        original = self.manifest.read_bytes().replace(b"[tool.uv]\n", b"[tool.uv]\n" + constraint)
        self.manifest.write_bytes(original)
        wheel(self.wheels, "fixture-tool", "2.0")
        self.aggregate_recipe()
        result = subprocess.run(["just", "update"], cwd=self.project, env=self.env, capture_output=True, encoding="utf-8", timeout=120)
        # uv 0.12.16 introduced requirement tables in build-constraint-dependencies.
        if uv_version < Version("0.12.16"):
            assert result.returncode != 0
            assert "Failed to parse" in result.stderr
            assert self.manifest.read_bytes() == original
            assert not (self.project / "uv.lock").exists()
            assert not (self.project / ".venv").exists()
            return
        assert result.returncode == 0, result.stderr
        assert "tool.uv.build-constraint-dependencies: fixture-tool==1.0 [resolver policy] -> ==1.0" in result.stdout
        assert "tool.uv.extra-build-dependencies.extension: fixture-tool==1.0 [isolated build dependency] -> ==1.0" in result.stdout
        assert self.installed_version(self.project, "fixture-tool") == "2.0"
        assert constraint in self.manifest.read_bytes()
        lock = tomllib.loads((self.project / "uv.lock").read_text(encoding="utf-8"))
        assert lock["manifest"]["build-constraints"] == [{"name": "fixture-tool", "specifier": "==1.0", "hashes": [digest]}]

    def test_aggregate_advances_build_and_audit_pins_on_successive_updates(self):
        declarations = (
            'dev=[{include-group="audit"}]\n'
            'audit=["fixture-tool<3", "semver==3.1.1"]\n'
            "build=['semver==3.1.1', \"fixture-tool==1.0\"] # keep\n"
            'custom=["semver<4"]\n'
        )
        before = (
            self.manifest.read_text(encoding="utf-8")
            .replace('dev=["fixture-tool==1.0", {include-group="tooling"}]\ntooling=["fixture-tool<3"]\n', declarations)
            .replace("[tool.uv]\n", '[build-system]\nrequires=["SemVer==3.1.1", "Fixture_Tool<3"] # backend inputs\n[tool.uv]\npackage=false\n')
            .replace("\n", "\r\n")
            .encode()
        )
        assert b"'semver==3.1.1'" in before
        self.manifest.write_bytes(before)
        wheel(self.wheels, "semver", "3.1.1")
        self.uv("lock")
        wheel(self.wheels, "fixture-tool", "2.0")
        wheel(self.wheels, "fixture-tool", "3.0")
        wheel(self.wheels, "semver", "4.0")
        self.aggregate_recipe()
        current_uv = self.uv("--version").stdout.split()[1]
        # Even the minimum installed uv (0.12.10) is ahead of this project's old pin.
        self.manifest.write_bytes(before.replace(f'required-version="=={current_uv}"'.encode(), b'required-version="==0.12.9"'))
        assert self.manifest.read_bytes() != before
        for version in ("3.1.2", "3.1.3"):
            wheel(self.wheels, "semver", version)
            env = self.env | ({"FIXTURE_HOMEBREW_AHEAD": current_uv} if version == "3.1.2" else {})
            result = subprocess.run(["just", "update"], cwd=self.project, env=env, capture_output=True, encoding="utf-8", timeout=120)
            assert result.returncode == 0, result.stderr
            if version == "3.1.2":
                assert f"Homebrew uv {current_uv} is already newer" in result.stdout
            expected = before.replace(b"semver==3.1.1", f"semver=={version}".encode()).replace(b"fixture-tool==1.0", b"fixture-tool==2.0")
            expected = expected.replace(b"SemVer==3.1.1", f"SemVer=={version}".encode())
            assert self.manifest.read_bytes() == expected
            assert self.installed_version(self.project, "semver") == version
            locked = tomllib.loads((self.project / "uv.lock").read_bytes().decode())["package"]
            assert [pkg["version"] for pkg in locked if pkg["name"] == "semver"] == [version]
        self.uv("lock", "--check")

    def test_aggregate_lists_verified_pin_and_updates_independent_group(self, subtests):
        scanner = self.independent_project()
        manifest = scanner / "pyproject.toml"
        with manifest.open("ab") as stream:
            stream.write(b'\n[dependency-groups]\ndev=["fixture-library==1.0"]\n')
        policy = self.project / "dependency-sources.toml"
        policy.write_bytes(
            b'schema=1\n[projects.main]\necosystem="python"\n[source-builds]\npackages=["fixture-tool"]\ngroup="dev"\n'
            b'[[source-builds.external]]\npackage="fixture-tool"\nplatform="linux-x86_64"\nmember="tool"\n'
            b'url="https://github.com/fixture/tool/releases/download/v1/file"\nsha256="' + b"a" * 64 + b'"\nwheel-member="fixture_tool-1.0.data/scripts/tool"\n'
        )
        self.aggregate_recipe()
        with self.manifest.open("ab") as stream:
            stream.write(
                b'\n[tool.research-repo-tools.deps.tools]\nformatter_pin="formatter"\n[tool.research-repo-tools.deps.tool-owners]\nformatter="homebrew"\n'
            )
        with (self.project / "justfile").open("ab") as stream:
            stream.write(b'\nformatter_pin := "2.1.0"\n')
        wheel(self.wheels, "fixture-tool", "2.0")
        for version in ("2.0", "3.0"):
            wheel(self.wheels, "fixture-library", version)
            result = subprocess.run(["just", "update"], cwd=self.project, env=self.env, capture_output=True, encoding="utf-8", timeout=120)
            assert result.returncode == 0, result.stderr
            assert "justfile formatter_pin: formatter==2.1.0 [homebrew, deps.tools.formatter_pin]" in result.stdout
            assert "pyproject.toml dependency-groups.dev: fixture-tool==1.0 [dependency-sources.toml source-builds.external" in result.stdout
            assert f"tooling/scanner/pyproject.toml dependency-groups.dev: fixture-library=={version}" in result.stdout
            assert self.installed_version(scanner, "fixture-library") == version
            assert self.installed_version(self.project, "fixture-tool") == "1.0"
        self.manifest.write_bytes(self.manifest.read_bytes().replace(b"fixture-tool==1.0", b"fixture-tool==2.0"))
        paths = [p / name for p in (self.project, scanner) for name in ("pyproject.toml", "uv.lock")]
        snapshot = {p: p.read_bytes() for p in paths}
        original = policy.read_bytes()
        for member, diagnostic in (
            (b"fixture_tool-1.0.data/scripts/tool", "conflicts with verified wheel-member"),
            (b"fixture_tool/tool", "missing version-specific verified wheel-member evidence"),
        ):
            with subtests.test(member=member):
                policy.write_bytes(original.replace(b"fixture_tool-1.0.data/scripts/tool", member))
                result = subprocess.run(["just", "update"], cwd=self.project, env=self.env, capture_output=True, encoding="utf-8", timeout=120)
                assert result.returncode != 0
                assert diagnostic in result.stderr
                assert {p: p.read_bytes() for p in paths} == snapshot
                assert self.installed_version(self.project, "fixture-tool") == "1.0"

    def test_workspace_update_preserves_and_reports_member_owned_pin(self):
        member = self.project / "member/pyproject.toml"
        member.parent.mkdir()
        member.write_bytes(b'[project]\nname="member"\nversion="1.0"\nrequires-python=">=3.15"\n[dependency-groups]\ncustom=["member-tool==1.0"]\n')
        (self.project / "dependency-sources.toml").write_bytes(
            b'schema=1\n[projects.member]\necosystem="python"\ndirectory="member"\n'
            b'[sources.member-tool]\nproject="member"\npackage="member-tool"\nversion="1.0"\n'
        )
        with self.manifest.open("ab") as stream:
            stream.write(b'[tool.uv.workspace]\nmembers=["member"]\n')
        for version in ("1.0", "2.0"):
            wheel(self.wheels, "member-tool", version)
        wheel(self.wheels, "fixture-tool", "2.0")
        self.aggregate_recipe()
        result = subprocess.run(["just", "update"], cwd=self.project, env=self.env, capture_output=True, encoding="utf-8", timeout=120)
        assert result.returncode == 0, result.stderr
        assert "member/pyproject.toml dependency-groups.custom: member-tool==1.0 [dependency-sources.toml sources.member-tool]" in result.stdout
        assert tomllib.loads(member.read_bytes().decode())["dependency-groups"]["custom"] == ["member-tool==1.0"]
        assert self.installed_version(self.project, "fixture-tool") == "2.0"

    def test_aggregate_reports_effective_main_and_independent_tool_configurations(self):
        scanner = self.independent_project()
        with self.manifest.open("ab") as stream:
            stream.write(b'[tool.research-repo-tools.toolchain.binaries]\nrumdl="9.0.0"\n')
        with (scanner / "pyproject.toml").open("ab") as stream:
            stream.write(b'[tool.research-repo-tools.toolchain.binaries]\ndprint="2.0.0"\n')
        selected = self.project / "tools.toml"
        selected.write_bytes(b'[deps]\npython-projects=["tooling/scanner"]\n[toolchain.binaries]\ngitleaks="1.0.0"\n')
        with (
            attribute(python_updates.toolchain.Runtime, "inspect", returns([])),
            attribute(python_updates.toolchain.Runtime, "project_environment", returns(self.env)),
            redirect_stdout(io.StringIO()) as output,
            redirect_stderr(io.StringIO()) as errors,
        ):
            result = cli.main(["--root", str(self.project), "--config", str(selected), "deps", "update-python", "--all-projects"])
        assert result == 0, errors.getvalue()
        assert "tools.toml toolchain.binaries.gitleaks: 1.0.0 [toolchain upgrade]" in output.getvalue()
        assert "tooling/scanner/pyproject.toml tool.research-repo-tools.toolchain.binaries.dprint: 2.0.0 [toolchain upgrade]" in output.getvalue()
        assert "rumdl" not in output.getvalue()

    def test_aggregate_refines_intel_macos_lock_and_restores_inactive_downgrade(self):
        intel = "sys_platform == 'darwin' and platform_machine == 'x86_64'"
        elsewhere = "sys_platform != 'darwin' or platform_machine != 'x86_64'"
        constraints = [f"semgrep==1.182.1; {intel}", f"semgrep>=1.186.0; {elsewhere}"]
        self.manifest.write_bytes(
            self.manifest.read_bytes().replace(b'tooling=["fixture-tool<3"]', b'tooling=["fixture-tool<3","semgrep"]')
            + ('no-build-package=["semgrep"]\nconstraint-dependencies=' + json.dumps(constraints) + "\n").encode()
        )
        for version in ("1.182.1", "1.186.0"):
            wheel(self.wheels, "semgrep", version)
        self.uv("sync", "--group", "dev")
        lock = self.project / "uv.lock"

        def branches():
            return {pkg["version"]: pkg["resolution-markers"] for pkg in tomllib.loads(lock.read_text(encoding="utf-8"))["package"] if pkg["name"] == "semgrep"}

        assert set(branches()) == {"1.182.1", "1.186.0"}
        assert all(len(markers) == 1 for markers in branches().values())
        for version in ("1", "2"):
            wheel(self.wheels, "implementation-dependency", version)
        forks = (
            'implementation-dependency==1; platform_python_implementation == "PyPy"',
            'implementation-dependency==2; platform_python_implementation != "PyPy"',
        )
        wheel(self.wheels, "fixture-tool", "2.0", forks)
        wheel(self.wheels, "semgrep", "1.188.0")
        self.aggregate_recipe()

        def update():
            return subprocess.run(["just", "update"], cwd=self.project, env=self.env, capture_output=True, encoding="utf-8", timeout=120, check=False)

        result = update()
        assert result.returncode == 0, result.stderr
        assert set(branches()) == {"1.182.1", "1.188.0"}
        assert all(len(markers) == 2 for markers in branches().values()), branches()
        assert "tool.uv.constraint-dependencies: semgrep==1.182.1" in result.stdout
        original = lock.read_bytes(), self.manifest.read_bytes()
        result = update()
        assert result.returncode == 0, result.stderr
        assert (lock.read_bytes(), self.manifest.read_bytes()) == original
        wheel(self.wheels, "semgrep", "1.181.0")
        self.manifest.write_bytes(original[1].replace(b"semgrep==1.182.1", b"semgrep==1.181.0"))
        before = self.manifest.read_bytes()
        installed = self.installed_version(self.project, "semgrep")
        result = update()
        assert result.returncode != 0
        assert "refusing dependency downgrade" in result.stderr
        assert (lock.read_bytes(), self.manifest.read_bytes()) == (original[0], before)
        assert self.installed_version(self.project, "semgrep") == installed

    def test_aggregate_retains_explicit_local_build_while_upgrading_other_pins(self):
        original = self.manifest.read_bytes().replace(b'tooling=["fixture-tool<3"]', b'tooling=["fixture-tool<3", "engine==1.0+cpu"]')
        self.manifest.write_bytes(original)
        wheel(self.wheels, "engine", "1.0+cpu")
        wheel(self.wheels, "engine", "2.0+gpu")
        wheel(self.wheels, "fixture-tool", "2.0")
        assert self.all_projects() == (0, "")
        assert self.manifest.read_bytes() == original.replace(b"fixture-tool==1.0", b"fixture-tool==2.0")
        assert self.installed_version(self.project, "engine") == "1.0+cpu"
        self.uv("lock", "--check")

    def test_group_update_preserves_inherited_tools_and_supplier_at_resolution(self):
        original = self.manifest.read_bytes().replace(b'dev=["fixture-tool==1.0"', b'dev=["research-repo-tools==1.0", "ruff==1.0", "fixture-tool==1.0"')
        self.manifest.write_bytes(original)
        for package in ("research-repo-tools", "ruff"):
            for version in ("1.0", "2.0"):
                wheel(self.wheels, package, version)
        wheel(self.wheels, "fixture-tool", "2.0")
        changes = dependencies.update_project_groups(self.manifest, uv="uv", env=self.env, toolchain=config.ToolchainSettings(inherit_python_tools=True))
        assert changes == {"fixture-tool": ("1.0", "2.0")}
        assert self.manifest.read_bytes() == original.replace(b"fixture-tool==1.0", b"fixture-tool==2.0")
        locked = {pkg["name"]: pkg["version"] for pkg in tomllib.loads((self.project / "uv.lock").read_bytes().decode())["package"]}
        assert (locked["research-repo-tools"], locked["ruff"], locked["fixture-tool"]) == ("1.0", "1.0", "2.0")

    def test_inline_groups_identify_the_required_edit_before_resolution(self):
        original = b'dependency-groups = { dev = ["fixture-tool==1.0"] } # keep\r\n'
        self.manifest.write_bytes(original)
        with (
            attribute(dependencies, "run_safe_command", Recorder()) as resolver,
            pytest.raises(ValueError, match=r"\[dependency-groups\]\.dev.*standalone assignment.*inline tables"),
        ):
            dependencies.update_project_groups(self.manifest, uv="uv", env=self.env, toolchain=config.ToolchainSettings())
        assert not resolver.calls
        assert self.manifest.read_bytes() == original
        assert not (self.project / "uv.lock").exists()

    def test_nonregistry_sources_keep_their_pins_in_both_update_paths(self):
        text = (
            '[project]\nname="consumer"\nversion="0.1"\nrequires-python=">=3.15"\n'
            '[dependency-groups]\ndev=["Local_Tool==1", "url-tool==2", "workspace-tool==3"]\n'
            '[tool.uv.sources]\nlocal-tool={path="../tool"}\nworkspace-tool={workspace=true}\n'
            'url-tool=[{url="https://example.invalid/tool.whl", marker="sys_platform == \'win32\'"}]\n'
        )
        self.manifest.write_bytes(text.encode())
        assert dependencies.parse_project(text)[1] == []
        with attribute(dependencies, "run_safe_command", Recorder()) as resolver:
            assert dependencies.update_project_groups(self.manifest, uv="uv", env=self.env, toolchain=config.ToolchainSettings()) == {}
        assert not resolver.calls
        assert self.manifest.read_bytes() == text.encode()

    def test_all_projects_upgrade_keeps_independent_requirements_and_environments(self):
        scanner = self.independent_project()
        original = (scanner / "pyproject.toml").read_bytes()
        wheel(self.wheels, "fixture-tool", "2.0")
        wheel(self.wheels, "fixture-library", "2.0")
        assert self.all_projects() == (0, "")
        assert (scanner / "pyproject.toml").read_bytes() == original
        assert self.installed_version(self.project, "fixture-tool") == "2.0"
        assert self.installed_version(scanner, "fixture-library") == "2.0"

    def test_excluded_workspace_project_updates_its_own_lock_and_environment(self):
        scanner = self.independent_project()
        with self.manifest.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write('[tool.uv.workspace]\nmembers=["tooling/*"]\nexclude=["tooling/scanner"]\n')
        wheel(self.wheels, "fixture-library", "2.0")
        assert self.all_projects() == (0, "")
        assert self.installed_version(scanner, "fixture-library") == "2.0"
        assert "fixture-library" not in (self.project / "uv.lock").read_text(encoding="utf-8")

    def test_late_sync_failure_restores_all_projects_and_original_environments(self):
        scanner = self.independent_project()
        paths = [project / name for project in (self.project, scanner) for name in ("pyproject.toml", "uv.lock")]
        original = {path: path.read_bytes() for path in paths}
        wheel(self.wheels, "fixture-tool", "2.0")
        wheel(self.wheels, "fixture-library", "2.0")
        injected = False

        def sync_then_fail(command, args, **kwargs):
            nonlocal injected
            result = run_command_live(command, args, **kwargs)
            if args[0] == "sync" and kwargs["cwd"] == scanner and not injected:
                injected = True
                raise subprocess.CalledProcessError(23, [command, *args], stderr="injected late synchronization failure")
            return result

        with attribute(python_updates, "run_command_live", sync_then_fail):
            code, diagnostic = self.all_projects()
        assert code == 1
        assert "injected late synchronization failure" in diagnostic
        assert {path: path.read_bytes() for path in paths} == original
        assert self.installed_version(self.project, "fixture-tool") == "1.0"
        assert self.installed_version(scanner, "fixture-library") == "1.0"
        assert self.all_projects() == (0, "")  # Recovery permits a normal retry.

    def test_independent_lock_downgrade_rolls_back_earlier_root_changes(self):
        scanner = self.independent_project()
        # Establish an independently constrained transitive at the higher version.
        wheel(self.wheels, "fixture-lib", "2.0")
        wheel(self.wheels, "fixture-lib", "1.0")
        wheel(self.wheels, "fixture-library", "1.1", ("fixture-lib==2.0",))
        assert self.all_projects() == (0, "")
        paths = [project / name for project in (self.project, scanner) for name in ("pyproject.toml", "uv.lock")]
        before = {path: path.read_bytes() for path in paths}
        wheel(self.wheels, "fixture-library", "2.0", ("fixture-lib==1.0",))
        wheel(self.wheels, "fixture-tool", "2.0")
        code, diagnostic = self.all_projects()
        assert code == 1
        assert "fixture-lib 2.0 -> 1.0" in diagnostic
        assert {path: path.read_bytes() for path in paths} == before
        assert self.installed_version(self.project, "fixture-tool") == "1.0"
        assert self.installed_version(scanner, "fixture-library") == "1.1"

    def test_nested_project_launches_ignore_inherited_environment_and_keep_interpreters_separate(self, subtests):
        scanner = self.project / "tooling/scanner"
        scanner.mkdir(parents=True)
        environment = {key: value for key, value in self.env.items() if key not in {"UV_PYTHON", "UV_PYTHON_DOWNLOADS", "UV_OFFLINE"}}
        package = wheel(self.wheels, "fixture-scanner", "1.0")
        with zipfile.ZipFile(package, "a") as archive:
            archive.writestr("fixture_scanner-1.0.dist-info/entry_points.txt", "[console_scripts]\nfixture-scanner = fixture_scanner:main\n")
            archive.writestr(
                "fixture_scanner.py", "import json,sys\ndef main(): print(json.dumps({'prefix':sys.prefix,'version':list(sys.version_info[:3])}))\n"
            )
        (scanner / "pyproject.toml").write_text(
            '[project]\nname="scanner"\nversion="0.1"\nrequires-python="==3.15.0"\ndependencies=["fixture-scanner==1.0"]\n'
            '[tool.uv]\nno-index=true\nfind-links=["../../../wheels"]\n',
            encoding="utf-8",
            newline="\n",
        )
        environment.update(UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never")
        self.uv("sync", "--group", "dev")
        (scanner / ".python-version").write_bytes(b"3.15.0\n")
        synced = subprocess.run(
            ["uv", "sync", "--project", str(scanner), "--python", self.scanner_python], env=environment, capture_output=True, text=True, check=False, timeout=60
        )
        assert synced.returncode == 0, synced.stderr
        probe = self.root / "probe.py"
        probe.write_text(
            "import json,shutil,subprocess,sys\n"
            "print(json.dumps({'prefix':sys.prefix,'version':list(sys.version_info[:3]),'scanner':shutil.which('fixture-scanner')}))\n"
            "subprocess.run(['fixture-scanner'],check=True)\n",
            encoding="utf-8",
            newline="\n",
        )
        environment["VIRTUAL_ENV"] = str(self.root / "unrelated active environment")
        args = [
            "uv",
            "run",
            "--locked",
            "--no-active",
            "--managed-python",
            "--project",
            str(scanner),
            "uv",
            "run",
            "--locked",
            "--no-active",
            "--project",
            str(self.project),
            "--group",
            "dev",
            "python",
            "-I",
            "-X",
            "utf8",
            str(probe),
        ]
        # Also cover a consumer's outer native-validation launch.
        for prefix in ([], ["uv", "run", "--locked", "--no-active", "--managed-python", "--project", str(self.project), "--group", "dev"]):
            with subtests.test(outer_native=bool(prefix)):
                result = subprocess.run([*prefix, *args], env=environment, capture_output=True, text=True, encoding="utf-8", check=False, timeout=60)
                assert result.returncode == 0, result.stderr
                assert "VIRTUAL_ENV" not in result.stderr
                assert "warning:" not in result.stderr.lower()
                records = [json.loads(line) for line in result.stdout.splitlines()]
                wrapper = next(record for record in records if "scanner" in record)
                native = next(record for record in records if "scanner" not in record)
                assert wrapper["version"] == [3, 15, 1]
                assert Path(wrapper["prefix"]).samefile(self.project / ".venv")
                assert native["version"] == [3, 15, 0]
                assert Path(native["prefix"]).samefile(scanner / ".venv")
                assert Path(wrapper["scanner"]).parent.samefile(scanner / ".venv" / ("Scripts" if os.name == "nt" else "bin"))
