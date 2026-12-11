"""Portable ownership and stale-pin contracts for installed packages."""

import io
import json
import os
import subprocess
import tempfile
import tomllib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

from research_repo_tools import cli, config, tool_pins, toolchain, toolchain_clean, toolchain_config, uv_update
from research_repo_tools.toml_source import string_literal
from tests.fixtures import directory_alias


class TestOwnersConsumer:
    def invoke(self, root, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = cli.main(["--root", str(root), *arguments])
        return status, stdout.getvalue(), stderr.getvalue()

    def managed_interpreters(self, resources, versions, payload):
        temporary = resources.enter_context(tempfile.TemporaryDirectory(prefix="cleanup café "))
        root = Path(temporary).resolve()
        (root / "pyproject.toml").write_bytes(b'[tool.uv]\nrequired-version="==0.13.7"\n')
        (root / ".python-version").write_bytes(b"3.15\n")
        tools = root / "uv tools"
        tools.mkdir()
        resources.enter_context(patch.dict(os.environ, {"RESEARCH_REPO_TOOLS_HOME": str(root / "managed"), "VIRTUAL_ENV": "", "UV_PROJECT_ENVIRONMENT": ""}))
        settings = config.load(root=root)
        runtime = toolchain.Runtime(toolchain_config.load(settings))
        systems = {"apple-darwin": "macos", "unknown-linux-gnu": "linux", "pc-windows-msvc": "windows"}
        system = next(value for suffix, value in systems.items() if runtime.host.endswith(suffix))
        arch = runtime.host.split("-", 1)[0]
        entries = []
        paths = []
        for version in versions:
            key = f"cpython-{version}-{system}-{arch}-none"
            directory = runtime.base / "python" / key
            directory.mkdir(parents=True)
            interpreter = directory / "interpreter"
            interpreter.write_bytes(payload)
            paths.append(directory)
            entries.append(dict(key=key, version=version, path=str(interpreter), os=system, arch=arch, implementation="cpython", variant="default"))

        def inventory(command, args, **kwargs):
            assert args[:2] in (["python", "list"], ["tool", "dir"])
            return subprocess.CompletedProcess([], 0, json.dumps(entries) if args[:2] == ["python", "list"] else str(tools), "")

        resources.enter_context(patch.object(toolchain.Runtime, "uv_status", return_value=toolchain.Status("uv", "0.13.7", "0.13.7", "mock-uv", True)))
        resources.enter_context(patch.object(toolchain_clean, "run_safe_command", side_effect=inventory))
        environment = root / ".venv"
        environment.mkdir()
        return settings, environment / "pyvenv.cfg", paths

    def test_cleanup_preserves_case_variant_home_and_rejects_duplicate_ownership(self, resources, subtests):
        settings, configuration, (old, current) = self.managed_interpreters(resources, ("3.13.7", "3.15.1"), b"retained interpreter")
        configuration.write_bytes(f"HoMe = {old}\r\nexecutable = {current / 'interpreter'}\r\n".encode("utf-8"))
        plan = toolchain_clean.plan_clean(settings)
        assert plan.removals == ()
        toolchain_clean.apply_clean(plan, settings)
        for duplicate in ("home", "HOME"):
            configuration.write_bytes(f"home = {old}\n{duplicate} = {current}\n".encode("utf-8"))
            with subtests.test(duplicate=duplicate), pytest.raises(ValueError, match="duplicate"):
                toolchain_clean.plan_clean(settings)
        assert all((path / "interpreter").is_file() for path in (old, current))

    def test_cleanup_preserves_interpreter_and_unknown_alias_identities(self, resources):
        payload = b"retained interpreter\r\n"
        settings, configuration, (protected, linked, obsolete, current) = self.managed_interpreters(
            resources, ("3.13.7", "3.13.8", "3.13.9", "3.15.1"), payload
        )
        home_alias = protected.with_name(protected.name.upper())
        linked_alias = linked.with_name(linked.name.upper())
        with directory_alias(protected, home_alias), directory_alias(linked, linked_alias):
            configuration.write_bytes(f"home = {home_alias}\r\nexecutable = {home_alias / 'interpreter'}\r\n".encode())
            before = configuration.read_bytes()
            link = linked.parent / "unrecognized-user-alias"
            if os.name == "nt":
                subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(linked_alias)], check=True, capture_output=True, timeout=30)
                assert link.is_junction()
            else:
                link.symlink_to(linked_alias, target_is_directory=True)
                assert link.is_symlink()
            assert link.resolve().samefile(linked)
            plan = toolchain_clean.plan_clean(settings)
            assert [removal.path for removal in plan.removals] == [obsolete]
            toolchain_clean.apply_clean(plan, settings)
        assert not obsolete.exists()
        assert link.is_symlink() or link.is_junction()
        assert configuration.read_bytes() == before
        for retained in (protected, linked, current):
            assert (retained / "interpreter").read_bytes() == payload

    def test_package_manager_upgrade_reconciles_only_the_project_uv_pin(self, subtests):
        for build in (" (Homebrew)", ""):
            with subtests.test(build=build), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                manifest = root / "pyproject.toml"
                before = b"[tool.uv]\r\nrequired-version = '==0.13.9' # keep\r\n[tool.other]\r\nversion = '0.13.9'\r\n"
                manifest.write_bytes(before)
                binary = root / ("uv.exe" if os.name == "nt" else "uv")
                binary.touch()

                def run(command, args, **kwargs):
                    assert command == str(binary)
                    outputs = {("--version",): f"uv 0.13.10{build}", ("tool", "dir", "--no-config"): str(root / "tools")}
                    return subprocess.CompletedProcess([], 0, outputs[tuple(args)], "")

                with (
                    patch.dict(os.environ, {"AXOUPDATER_CONFIG_PATH": str(root)}),
                    patch.object(uv_update, "resolve_executable", return_value=binary),
                    patch.object(uv_update, "run_safe_command", side_effect=run),
                ):
                    status, preview, error = self.invoke(root, "deps", "update-uv", "--dry-run")
                    assert status == 0, error
                    assert "0.13.9" in preview
                    assert "0.13.10" in preview
                    assert manifest.read_bytes() == before
                    status, _, error = self.invoke(root, "deps", "update-uv")
                    assert status == 0, error
                    assert manifest.read_bytes() == before.replace(b"==0.13.9", b"==0.13.10")

    def test_uv_tool_receipt_preview_stale_pin_apply_and_noop(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "pyproject.toml"
            before = b"[tool.uv]\r\nrequired-version = '==0.12.15' # keep\r\n"
            manifest.write_bytes(before)
            tools = root / "tools"
            environment = tools / "uv"
            scripts = environment / ("Scripts" if os.name == "nt" else "bin")
            scripts.mkdir(parents=True)
            binary = scripts / ("uv.exe" if os.name == "nt" else "uv")
            binary.write_bytes(b"native uv fixture")
            configuration = environment / "pyvenv.cfg"
            configuration.write_bytes(b"HoMe = interpreter\r\n")
            receipt = environment / "uv-receipt.toml"
            # JSON string quoting is also valid TOML for paths.
            receipt.write_bytes(
                (
                    '[tool]\npython="3.15"\nrequirements=[{name="uv"}]\nconstraints=[{name="uv",specifier=">=0.12"}]\n'
                    f'entrypoints=[{{name="uv",install-path={string_literal(str(binary))},from="uv"}}]\n'
                ).encode()
            )
            original_receipt = receipt.read_bytes()
            version = "0.12.19"
            operations = []

            def run(command, args, **kwargs):
                nonlocal version
                if args == ["--version"]:
                    output = f"uv {version}"
                elif args == ["tool", "dir", "--no-config"]:
                    output = str(tools)
                else:
                    assert args == ["tool", "upgrade", "uv", "--no-config", "--prerelease", "disallow", "--no-python-downloads"]
                    assert "UV_PYTHON" not in kwargs["env"]
                    operations.append(args)
                    version = "0.12.21"
                    output = ""
                return subprocess.CompletedProcess([command, *args], 0, output, "")

            with (
                patch.object(uv_update, "resolve_executable", return_value=binary),
                patch.object(uv_update, "run_safe_command", side_effect=run),
                patch.object(tool_pins, "run_safe_command", side_effect=run),
                patch.dict(os.environ, {"UV_PYTHON": "unrelated interpreter", "AXOUPDATER_CONFIG_PATH": str(root / "standalone")}),
            ):
                configuration.write_bytes(b"HoMe = interpreter\r\nhome = other interpreter\r\n")
                status, _, error = self.invoke(root, "deps", "update-uv", "--dry-run")
                assert status == 1
                assert "duplicate" in error
                assert operations == []
                assert manifest.read_bytes() == before
                configuration.write_bytes(b"HoMe = interpreter\r\n")
                status, output, error = self.invoke(root, "deps", "update-uv", "--dry-run")
                assert status == 0, error
                assert "uv owner: uv-tool" in output
                assert operations == []
                assert manifest.read_bytes() == before
                assert self.invoke(root, "deps", "update-uv")[0] == 0
                expected = before.replace(b"0.12.15", b"0.12.21")
                assert manifest.read_bytes() == expected
                assert self.invoke(root, "deps", "update-uv")[0] == 0
                assert manifest.read_bytes() == expected
            assert receipt.read_bytes() == original_receipt
            assert tomllib.loads(manifest.read_text())["tool"]["uv"]["required-version"] == "==0.12.21"

    def test_mixed_cargo_and_homebrew_inventory_preview_and_apply(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            justfile = root / "justfile"
            before = b'cargo_pin := "1.0.0" # keep\r\nformat_pin := "0.1.0"\r\n'
            justfile.write_bytes(before)
            (root / "pyproject.toml").write_bytes(
                b'[tool.research-repo-tools.deps.tools]\ncargo_pin="cargo-nextest"\nformat_pin="dprint"\n'
                b'[tool.research-repo-tools.deps.tool-owners]\ndprint="homebrew"\n'
            )
            prefix = root / "brew" / "dprint"
            binary = prefix / "bin" / "dprint"
            binary.parent.mkdir(parents=True)
            binary.touch()

            def run(command, args, **kwargs):
                outputs = {
                    ("cargo", "install", "--list"): "cargo-nextest v1.2.0:\n    cargo-nextest\n",
                    ("brew", "--prefix", "dprint"): str(prefix),
                    ("brew", "list", "--versions", "dprint"): "dprint 0.60.1",
                    (str(binary), "--version"): "dprint 0.60.1",
                }
                return subprocess.CompletedProcess([], 0, outputs[(command, *args)], "")

            with (
                patch.object(tool_pins, "run_safe_command", side_effect=run),
                patch.object(tool_pins.shutil, "which", return_value=str(binary)),
            ):
                status, output, error = self.invoke(root, "deps", "update-tools", "--dry-run")
                assert status == 0, error
                assert "format_pin" in output
                assert "0.60.1" in output
                assert justfile.read_bytes() == before
                assert self.invoke(root, "deps", "update-tools")[0] == 0
                assert justfile.read_bytes() == before.replace(b"1.0.0", b"1.2.0").replace(b"0.1.0", b"0.60.1")
                status, output, error = self.invoke(root, "deps", "update-tools")
                assert status == 0, error
                assert "Unchanged format_pin" in output

    def test_managed_just_rejects_competing_authority(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".python-version").write_bytes(b"3.15\n")
            manifest = root / "pyproject.toml"
            before = b'[tool.uv]\nrequired-version="==0.12.23"\n[tool.research-repo-tools.toolchain.binaries]\njust="1.58.0"\n'
            manifest.write_bytes(before)
            status, _, error = self.invoke(root, "toolchain", "check")
            assert status == 1
            assert "Just is supplied by rust-just" in error
            assert manifest.read_bytes() == before

    def test_homebrew_nextest_multiline_version_and_rejection_preserve_pins(self, subtests):
        version = "0.9.146"
        native = f"cargo-nextest {version} (abc123 2026-10-01)\nrelease: {version}\ncommit-hash: abc123\n"
        for output, inventory, valid in (
            (native, version, True),
            (native.replace(f"release: {version}", "release: 0.9.145"), version, False),
            (native + f"release: {version}\n", version, False),
            (native, "0.9.145", False),
            (native.replace(version, version + "-rc.1"), version, False),
        ):
            with subtests.test(output=output, inventory=inventory), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                justfile = root / "justfile"
                before = b'nextest_pin := "0.9.100" # keep\r\n'
                justfile.write_bytes(before)
                (root / "pyproject.toml").write_bytes(
                    b'[tool.research-repo-tools.deps.tools]\nnextest_pin="cargo-nextest"\n'
                    b'[tool.research-repo-tools.deps.tool-owners]\ncargo-nextest="homebrew"\n'
                )
                prefix = root / "brew" / "cargo-nextest"
                binary = prefix / "bin" / "cargo-nextest"
                binary.parent.mkdir(parents=True)
                binary.touch()

                def run(command, args, **_kwargs):
                    outputs = {
                        ("brew", "--prefix", "cargo-nextest"): str(prefix),
                        ("brew", "list", "--versions", "cargo-nextest"): f"cargo-nextest {inventory}",
                        (str(binary), "--version"): output,
                    }
                    return subprocess.CompletedProcess([], 0, outputs[(command, *args)], "")

                with patch.object(tool_pins, "run_safe_command", side_effect=run), patch.object(tool_pins.shutil, "which", return_value=str(binary)):
                    status, _, error = self.invoke(root, "deps", "update-tools", "--dry-run")
                    assert status == (0 if valid else 1), error
                    assert justfile.read_bytes() == before
                    status, report, error = self.invoke(root, "deps", "update-tools")
                    assert status == (0 if valid else 1), error
                    assert justfile.read_bytes() == (before.replace(b"0.9.100", version.encode()) if valid else before)
                    if valid:
                        assert self.invoke(root, "deps", "update-tools")[0] == 0
                    else:
                        assert "Verified homebrew" not in report
                        assert "Traceback" not in error
