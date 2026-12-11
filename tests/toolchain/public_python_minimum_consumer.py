"""Native installed-release adoption and independently installable applications."""

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

import pytest
from packaging.specifiers import SpecifierSet

from research_repo_tools import cli, config, python_adoption, toolchain, toolchain_config
from research_repo_tools.changelog import template
from research_repo_tools.python_baseline import baseline
from research_repo_tools.toml_source import string_literal
from tests.fixture_environment import git_environment
from tests.toolchain.adoption_support import consumer as consumer


class TestPythonMinimumConsumer:
    def test_kernel_probe_timeout_rebuilds_registration(self, consumer, monkeypatch):
        root, calls = consumer
        python_adoption.apply_python_adoption(python_adoption.plan_python_adoption(config.load(root=root)))
        execute = python_adoption.run_safe_command

        def timeout_probe(command, args, **kwargs):
            if "-c" in args and args[-1] == "research-repo-tools":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return execute(command, args, **kwargs)

        monkeypatch.setattr(python_adoption, "run_safe_command", timeout_probe)
        repeat = python_adoption.plan_python_adoption(config.load(root=root))
        assert not repeat.changed_paths
        python_adoption.apply_python_adoption(repeat)
        assert sum(args[:2] == ["-m", "ipykernel"] for _, args, _, _ in calls) == 2

    @pytest.mark.parametrize(
        "case",
        [
            "old-interpreter",
            "missing-kernel",
            "trailing-separator",
            "trailing-dot",
            "missing-connection",
            "mapping",
            "utf-16",
            "utf-8-sig",
            "interrupt-mode",
            "invalid-env",
            "custom-metadata",
        ],
    )
    def test_kernel_is_checked_even_without_declaration_changes(self, consumer, case):
        root, calls = consumer
        first = python_adoption.plan_python_adoption(config.load(root=root))
        python_adoption.apply_python_adoption(first)
        kernel = root / ".venv/share/jupyter/kernels/research-repo-tools/kernel.json"
        expected = json.loads(kernel.read_bytes())
        argv = expected["argv"]
        overrides = {
            "old-interpreter": {"argv": ["old-removed-python", *argv[1:]]},
            "trailing-separator": {"argv": [argv[0] + os.sep, *argv[1:]]},
            "trailing-dot": {"argv": [argv[0] + os.sep + ".", *argv[1:]]},
            "missing-connection": {"argv": argv[:3]},
            "mapping": {"argv": {"module": "ipykernel_launcher"}},
            "interrupt-mode": {"interrupt_mode": "unknown"},
            "invalid-env": {"env": 42},
            "custom-metadata": {"metadata": {"consumer": {"purpose": "analysis"}}, "display_name": "Research café"},
        }
        encoding = case if case in {"utf-16", "utf-8-sig"} else "utf-8"
        payload = json.dumps(expected | overrides.get(case, {}), ensure_ascii=False).encode(encoding)
        if case == "missing-kernel":
            kernel.unlink()
        else:
            kernel.write_bytes(payload)
        repeat = python_adoption.plan_python_adoption(config.load(root=root))
        assert not repeat.changed_paths
        python_adoption.apply_python_adoption(repeat)
        installations = sum(args[:2] == ["-m", "ipykernel"] for _command, args, _cwd, _env in calls)
        if case == "custom-metadata":
            assert kernel.read_bytes() == payload
            assert installations == 1
        else:
            assert json.loads(kernel.read_text(encoding="utf-8")) == expected
            assert installations == 2

    def test_rust_adoption_preserves_inline_table_fields_comments_and_crlf(self):
        from research_repo_tools.toolchain_config import adopted_rust_pin

        source = b'# channel="1.80.0"\r\n"toolchain" = { components = ["clippy"], \'channel\' = \'1.80.0\', profile = "minimal" } # pin\r\n'
        assert adopted_rust_pin(source, "1.80.0") == source
        assert adopted_rust_pin(source, "1.100.1") == source.replace(b"'1.80.0'", b"'1.100.1'")

    @pytest.mark.parametrize("track_msrv", [False, True])
    def test_adopt_repins_runtime_extras_and_groups_in_one_resolution(self, track_msrv, capsys):
        authority = baseline()
        registry = os.environ["RRT_TEST_REGISTRY"]
        uv_version = subprocess.run(["uv", "--version"], capture_output=True, encoding="utf-8", timeout=30, check=True).stdout.split()[1]
        with tempfile.TemporaryDirectory(prefix="adoption runtime pins ") as directory:
            root = Path(directory).resolve()
            source = root / "pin_consumer"
            source.mkdir()
            (source / "__init__.py").write_bytes(b"import research_repo_tools\n")
            manifest = root / "pyproject.toml"
            original = (
                '[build-system]\nrequires=["hatchling==1.32.4"]\nbuild-backend="hatchling.build"\n'
                '[project]\nname="pin-consumer"\nversion="1.0.0"\n'
                f"requires-python={json.dumps(authority.minimum_requirement)}\n"
                'dependencies=["research-repo-tools==0.0.0"]\n'
                "[project.optional-dependencies]\nchecks=[\"research-repo-tools[python-tools]==0.0.0; python_version >= '3.15'\"]\n"
                '[dependency-groups]\ntooling=["research-repo-tools==0.0.0"]\ndev=[{include-group="tooling"}]\n'
                f'[tool.uv]\nrequired-version="=={uv_version}"\nfind-links=[{string_literal(registry)}]\n'
            ).encode()
            original += b"[tool.research-repo-tools.toolchain]\ninherit-rust=true\n"
            if track_msrv:
                original += b"inherit-rust-msrv=true\n"
            rust = root / "rust-toolchain.toml"
            old = b'[toolchain]\r\nchannel = "1.80.0" # compiler\r\ncomponents=["clippy"]\r\ntargets=["wasm32-wasip1"]\r\nprofile="minimal"\r\n'
            rust.write_bytes(old)
            cargo = root / "Cargo.toml"
            minimum = b'[package]\nname="pin_consumer"\nversion="1.0.0"\nrust-version="1.78"\n'
            minimum += b"[package.metadata.analysis]\nmissing = nan # preserve metadata\n"
            cargo.write_bytes(minimum)
            manifest.write_bytes(original)
            (root / ".python-version").write_bytes(authority.selected.encode() + b"\n")
            command = ["--root", str(root), "toolchain", "adopt"]
            inventory = (".python-version", "Cargo.toml", "pin_consumer/__init__.py", "pyproject.toml", rust.name)
            with (
                patch.object(toolchain.Runtime, "sync"),
                patch.object(
                    python_adoption, "select_files", side_effect=lambda *_args, **_kwargs: (*inventory, "uv.lock") if (root / "uv.lock").exists() else inventory
                ),
            ):
                assert cli.main([*command, "--dry-run"]) == 0
                preview = capsys.readouterr().out
                assert "Would update: rust-toolchain.toml" in preview
                assert ("Would update: Cargo.toml" in preview) is track_msrv
                assert rust.read_bytes() == old
                assert cargo.read_bytes() == minimum
                assert manifest.read_bytes() == original
                assert not (root / "uv.lock").exists()
                assert not (root / ".venv").exists()
                assert cli.main([*command, "--apply"]) == 0
                assert rust.read_bytes() == old.replace(b"1.80.0", toolchain_config.shared_rust_channel().encode("ascii"))
                assert cargo.read_bytes() == (minimum.replace(b"1.78", toolchain_config.shared_rust_channel().encode("ascii")) if track_msrv else minimum)
            document = tomllib.loads(manifest.read_bytes().decode())
            pin = f"research-repo-tools=={authority.package_version}"
            assert document["project"]["dependencies"] == [pin]
            assert document["project"]["optional-dependencies"]["checks"] == [
                f'research-repo-tools[python-tools]=={authority.package_version}; python_version >= "3.15"'
            ]
            assert document["dependency-groups"] == {"tooling": [pin], "dev": [{"include-group": "tooling"}]}
            packages = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))["package"]
            assert [package["version"] for package in packages if package["name"] == "research-repo-tools"] == [authority.package_version]
            python = root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            result = subprocess.run(
                [
                    str(python),
                    "-I",
                    "-B",
                    "-X",
                    "utf8",
                    "-c",
                    "import pin_consumer; from importlib.metadata import version; print(version('research-repo-tools'))",
                ],
                cwd=root,
                capture_output=True,
                encoding="utf-8",
                timeout=30,
                check=True,
            )
            assert result.stdout.strip() == authority.package_version

    def test_malformed_target_tables_have_installed_cli_diagnostics(self, subtests):
        authority = baseline()
        for invalid, field in (
            ('[tool]\nruff="invalid"\n', "tool.ruff"),
            ("[tool]\nty=[]\n", "tool.ty"),
            ("[tool.ty]\nenvironment=false\n", "tool.ty.environment"),
        ):
            with subtests.test(field=field), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "pyproject.toml").write_bytes(
                    (
                        f"[project]\nrequires-python={json.dumps(authority.minimum_requirement)}\n"
                        f'[dependency-groups]\ntooling=["research-repo-tools=={authority.package_version}"]\n'
                        + invalid
                        + "[tool.uv]\npackage=false\n[tool.research-repo-tools.toolchain]\ninherit-python=true\n"
                    ).encode()
                )
                (root / ".python-version").write_bytes(authority.selected.encode() + b"\n")
                before = {path.name: path.read_bytes() for path in root.iterdir()}
                result = subprocess.run(
                    [sys.executable, "-I", "-B", "-X", "utf8", "-m", "research_repo_tools", "--root", str(root), "toolchain", "python-check"],
                    capture_output=True,
                    encoding="utf-8",
                    timeout=30,
                    check=False,
                )
                assert result.returncode == 1
                assert f"{field} must be a table" in result.stderr
                assert "Traceback" not in result.stderr
                assert before == {path.name: path.read_bytes() for path in root.iterdir()}

    def test_malformed_group_constraint_has_installed_cli_diagnostic(self):
        authority = baseline()
        with tempfile.TemporaryDirectory(prefix="invalid Python constraint ") as directory:
            root = Path(directory)
            (root / "pyproject.toml").write_bytes(
                (
                    '[project]\nname="invalid-constraint"\nversion="1.0.0"\n'
                    f"requires-python={json.dumps(authority.minimum_requirement)}\n"
                    f'[dependency-groups]\ntooling=["research-repo-tools=={authority.package_version}"]\n'
                    '[tool.uv]\npackage=true\ndependency-groups={tooling="invalid"}\n'
                    "[tool.research-repo-tools.toolchain]\ninherit-python=true\n"
                ).encode()
            )
            (root / ".python-version").write_bytes(authority.selected.encode() + b"\n")
            before = {path.name: path.read_bytes() for path in root.iterdir()}
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", "-m", "research_repo_tools", "--root", str(root), "toolchain", "python-check"],
                capture_output=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )
            assert result.returncode == 1
            assert "tool.uv.dependency-groups.tooling must be a table" in result.stderr
            assert "Traceback" not in result.stderr
            assert before == {path.name: path.read_bytes() for path in root.iterdir()}

    def test_standalone_bootstrap_adoption_and_application_installers(self, subtests):
        if os.environ.get("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS") == "1":
            pytest.skip("disposable Git initialization disabled")
        registry = os.environ.get("RRT_TEST_REGISTRY")
        if registry is None:
            pytest.fail("installed checks must supply the exact artifact registry")
        authority = baseline()
        with tempfile.TemporaryDirectory(prefix="minimum consumer café ") as directory:
            root = Path(directory).resolve()
            consumer = root / "application"
            consumer.mkdir()
            env = {key: value for key, value in git_environment().items() if key not in {"UV_PROJECT_ENVIRONMENT", "UV_PROJECT", "UV_PYTHON", "VIRTUAL_ENV"}}
            env["RESEARCH_REPO_TOOLS_HOME"] = str(root / "managed tools")
            env["UV_PYTHON_INSTALL_DIR"] = str(root / "managed Python")

            def run(arguments, *, cwd=consumer, check=True):
                result = subprocess.run(arguments, cwd=cwd, env=env, capture_output=True, encoding="utf-8", timeout=300, check=False)
                if check:
                    assert result.returncode == 0, f"{arguments}:\n{result.stdout}\n{result.stderr}"
                return result

            uv_version = run(["uv", "--version"]).stdout.split()[1]
            manifest = (
                '[build-system]\nrequires=["hatchling==1.32.4"]\nbuild-backend="hatchling.build"\n'
                '[project]\nname="minimum-consumer"\nversion="1.0.0"\nrequires-python=">=3.12,<4,!=3.15.1"\n'
                f'[dependency-groups]\ntooling=["research-repo-tools=={authority.package_version}"]\n'
                f'[tool.uv]\nrequired-version="=={uv_version}"\nfind-links=[{string_literal(registry)}]\n'
                '[tool.hatch.build.targets.wheel]\npackages=["minimum_consumer"]\n'
                "[tool.research-repo-tools.toolchain]\ninherit-python=false\n"
            )
            (consumer / "pyproject.toml").write_bytes(manifest.encode())
            (consumer / ".python-version").write_bytes(b"3.13\n")
            source = consumer / "minimum_consumer/__init__.py"
            source.parent.mkdir()
            source.write_bytes(b'CONTRACT = "unchanged scientific application"\n')
            (consumer / "python-bootstrap.py").write_bytes(template("python-bootstrap.py").encode())
            (consumer / "justfile").write_bytes(template("justfile").encode())
            metadata_file = root / "exact release.json"
            metadata_file.write_bytes(
                json.dumps({"info": {"name": "research-repo-tools", "version": authority.package_version, "requires_python": authority.requirement}}).encode()
            )
            env["UV_FIND_LINKS"] = registry
            run(["git", "init"])
            run(["git", "add", "."])

            def git_snapshot():
                return {path.relative_to(consumer / ".git").as_posix(): path.read_bytes() for path in (consumer / ".git").rglob("*") if path.is_file()}

            git_before = git_snapshot()
            before = {name: (consumer / name).read_bytes() for name in ("pyproject.toml", ".python-version", "minimum_consumer/__init__.py")}
            # Supply a genuinely older ambient interpreter. uvx must ignore the
            # consumer selector and resolve the installed release's own support.
            run(["uv", "venv", "--managed-python", "--python", "3.13", str(root / "old Python")])
            scripts = "Scripts" if os.name == "nt" else "bin"
            executable = "python.exe" if os.name == "nt" else "python"
            old_python = root / "old Python" / scripts / executable
            env["PATH"] = str(old_python.parent) + os.pathsep + env["PATH"]
            assert run([str(old_python), "--version"]).stdout.startswith("Python 3.13.")
            bootstrap = [
                "uvx",
                "--no-config",
                "--isolated",
                "--managed-python",
                "--python",
                authority.requirement,
                "--find-links",
                registry,
                "--from",
                f"research-repo-tools=={authority.package_version}",
                "research-repo-tools",
            ]
            stale = run([*bootstrap, "toolchain", "python-check"], check=False)
            assert stale.returncode == 1
            assert "project.requires-python" in stale.stderr
            assert "toolchain adopt --dry-run" in stale.stderr
            # Run the published helper under the old interpreter itself, and
            # through uv's isolated script path used by the Just recipes.
            helper = [str(old_python), str(consumer / "python-bootstrap.py"), authority.package_version, "--metadata-file", str(metadata_file)]
            script = [
                "uv",
                "run",
                "--no-config",
                "--no-project",
                "--isolated",
                "--managed-python",
                "--script",
                "python-bootstrap.py",
                authority.package_version,
                "--metadata-file",
                str(metadata_file),
            ]
            preview = run([*helper, "--dry-run"])
            assert "Would update: pyproject.toml" in preview.stdout
            assert before == {name: (consumer / name).read_bytes() for name in before}
            assert not (consumer / ".venv").exists()
            assert not (consumer / "uv.lock").exists()
            assert git_snapshot() == git_before
            run([*script, "--apply"])
            document = tomllib.loads((consumer / "pyproject.toml").read_bytes().decode())
            requirement = document["project"]["requires-python"]
            assert "3.13.99" not in SpecifierSet(requirement)
            assert "3.15.2" in SpecifierSet(requirement)
            assert "3.15.1" not in SpecifierSet(requirement)
            assert "4.0" not in SpecifierSet(requirement)
            assert source.read_bytes() == before["minimum_consumer/__init__.py"]
            assert git_snapshot() == git_before
            run([*bootstrap, "toolchain", "python-check"])
            applied = {name: (consumer / name).read_bytes() for name in ("pyproject.toml", ".python-version", "uv.lock")}
            environment = consumer / ".venv"
            environment_before = {
                path.relative_to(environment).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in environment.rglob("*") if path.is_file()
            }
            preview = run([*script, "--dry-run"])
            assert "Would update:" not in preview.stdout
            run([*helper, "--apply"])
            assert applied == {name: (consumer / name).read_bytes() for name in applied}
            assert git_snapshot() == git_before
            assert environment_before == {
                path.relative_to(environment).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in environment.rglob("*") if path.is_file()
            }

            run(["uv", "build", "--out-dir", str(root / "distributions")])
            artifacts = sorted(path for path in (root / "distributions").iterdir() if path.name.endswith((".whl", ".tar.gz")))
            assert len(artifacts) == 2
            for artifact in artifacts:
                with subtests.test(artifact=artifact.name):
                    if artifact.suffix == ".whl":
                        with zipfile.ZipFile(artifact) as archive:
                            data = archive.read(next(name for name in archive.namelist() if name.endswith("/METADATA")))
                    else:
                        with tarfile.open(artifact) as archive:
                            member = next(item for item in archive.getmembers() if item.name.endswith("/PKG-INFO"))
                            stream = archive.extractfile(member)
                            if stream is None:
                                pytest.fail("sdist PKG-INFO is not a regular file")
                            with stream:
                                data = stream.read()
                    metadata = BytesParser().parsebytes(data)
                    assert SpecifierSet(metadata["Requires-Python"]) == SpecifierSet(requirement)
                    assert metadata.get("Requires-Dist") is None, "application acquired a shared-tool runtime dependency"
                    rejected = run(["uv", "pip", "install", "--python", str(old_python), "--no-deps", str(artifact)], check=False)
                    assert rejected.returncode != 0
                    assert "current Python version" in rejected.stderr
                    assert "minimum-consumer" in rejected.stderr
                    independent = root / ("independent " + artifact.suffix)
                    request = str(SpecifierSet(f"=={authority.selected}.*") & SpecifierSet(requirement))
                    run(["uv", "venv", "--managed-python", "--python", request, str(independent)])
                    python = independent / scripts / executable
                    actual = run([str(python), "-I", "-X", "utf8", "-c", "import platform; print(platform.python_version())"]).stdout.strip()
                    assert actual in SpecifierSet(requirement)
                    run(["uv", "pip", "install", "--python", str(python), "--no-deps", str(artifact)])
                    result = run(
                        [
                            str(python),
                            "-I",
                            "-X",
                            "utf8",
                            "-c",
                            "import importlib.util, minimum_consumer; assert minimum_consumer.CONTRACT == 'unchanged scientific application'; assert importlib.util.find_spec('research_repo_tools') is None",
                        ]
                    )
                    assert result.returncode == 0
