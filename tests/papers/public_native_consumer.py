"""Read-only native discovery on each host, plus deterministic platform models."""

import contextlib
import io
import json
import os
import platform
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from research_repo_tools import tectonic
from research_repo_tools.cli import main
from research_repo_tools.process import ExecutableNotFoundError
from research_repo_tools.tectonic import discover_environment
from tests.doubles import attribute, returns, temporary_mapping


class TestNativeDiscovery:
    @pytest.fixture(autouse=True)
    def prepare_native_discovery(self, resources) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="native libraries café ")
        resources.callback(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_shell_assignments_preserve_utf8_with_ascii_stdout(self) -> None:
        assignments = {"PKG_CONFIG_PATH": "/tmp/café/分析's metadata", "TECTONIC_DEP_BACKEND": "pkg-config"}
        buffer = io.BytesIO()
        with io.TextIOWrapper(buffer, encoding="ascii", errors="strict", newline="\n") as output:
            with attribute(tectonic, "discover_environment", returns(assignments)), contextlib.redirect_stdout(output):
                assert main(["tectonic", "discover", "--format", "shell"]) == 0
            output.flush()
            payload = buffer.getvalue()
        decoded = payload.decode("utf-8")
        assert "café" in decoded
        assert "\\xe9" not in decoded
        actual = {}
        for line in decoded.splitlines():
            command, assignment = shlex.split(line)
            assert command == "export"
            key, value = assignment.split("=", 1)
            actual[key] = value
        assert actual == assignments
        assert list(actual) == sorted(assignments)

    def test_native_host_discovery_export_and_unchanged_environment(self) -> None:
        env = dict(os.environ)
        if platform.system() == "Windows":
            (self.root / "installed" / "x64-windows-static-md").mkdir(parents=True)
            env.update(TECTONIC_DEP_BACKEND="vcpkg", VCPKG_ROOT=str(self.root))
            env.pop("VCPKGRS_TRIPLET", None)
        else:
            assert shutil.which("pkg-config") is not None, "native tests require provisioned pkg-config (pkgconf on macOS)"
            metadata = self.root / "lib/pkgconfig"
            metadata.mkdir(parents=True)
            for package in ("fontconfig", "freetype2", "graphite2", "icu-uc", "libpng", "openssl", "zlib"):
                (metadata / f"{package}.pc").write_text(
                    f"Name: {package}\nDescription: synthetic discovery fixture\nVersion: 1.0\nLibs:\nCflags:\n", encoding="utf-8", newline="\n"
                )
            env.update(TECTONIC_DEP_BACKEND="pkg-config", PKG_CONFIG_PATH=str(metadata), PKG_CONFIG_LIBDIR=str(metadata))
        snapshot = dict(env)
        assignments = discover_environment(environment=env)
        assert env == snapshot
        assert "TECTONIC_DEP_BACKEND" in assignments
        command_file = self.root / "github environment"
        with temporary_mapping(os.environ, env, clear=True):
            process_snapshot = dict(os.environ)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                assert main(["tectonic", "discover"]) == 0
            assert json.loads(out.getvalue()) == assignments
            assert main(["tectonic", "export", "--file", str(command_file)]) == 0
            assert dict(os.environ) == process_snapshot
        assert command_file.read_bytes() == "".join(f"{key}={value}\n" for key, value in sorted(assignments.items())).encode("utf-8")

    def test_pkg_config_models_preserve_sysroot_and_report_all_missing(self) -> None:
        env = {"PATH": os.environ.get("PATH", ""), "PKG_CONFIG_PATH": "declared metadata", "PKG_CONFIG_SYSROOT_DIR": "declared root"}
        before = dict(env)
        calls = []

        def probe(command, args, **kwargs):
            calls.append((command, args, kwargs["env"]))
            return subprocess.CompletedProcess([command, *args], 1 if args[-1] in {"graphite2", "zlib"} else 0, "", "")

        with attribute(tectonic, "run_command", probe):
            with pytest.raises(ValueError, match="graphite2, zlib"):
                discover_environment(environment=env, system="Linux")
        assert [args for _, args, _ in calls] == [
            ["--exists", name] for name in ("freetype2", "graphite2", "icu-uc", "libpng", "zlib", "fontconfig", "openssl")
        ]
        assert all(environment["PKG_CONFIG_SYSROOT_DIR"] == "declared root" for _, _, environment in calls)
        assert env == before

    def test_windows_triplet_models_and_host_prerequisite_failures(self, subtests) -> None:
        env = {"TECTONIC_DEP_BACKEND": "vcpkg", "VCPKG_ROOT": str(self.root)}
        with pytest.raises(ValueError, match="provisioned"):
            discover_environment(environment=env, system="Windows")
        (self.root / "installed" / "arm64-windows-static-md").mkdir(parents=True)
        env["VCPKGRS_TRIPLET"] = "arm64-windows-static-md"
        assert discover_environment(environment=env, system="Windows")["VCPKGRS_TRIPLET"] == "arm64-windows-static-md"
        for triplet in ("../escape", "C:/escape", "", "x64\nwindows"):
            with subtests.test(triplet=triplet), pytest.raises(ValueError, match="triplet"):
                discover_environment(environment={**env, "VCPKGRS_TRIPLET": triplet}, system="Windows")
        for system in ("Unknown", ""):
            with subtests.test(system=system), pytest.raises(ValueError, match="unsupported"):
                discover_environment(environment={}, system=system)
        with pytest.raises(ValueError, match="pkg-config"):
            discover_environment(environment={"TECTONIC_DEP_BACKEND": "vcpkg"}, system="Linux")
        with pytest.raises(ExecutableNotFoundError):
            discover_environment(environment={"PATH": ""}, system="Linux")

    def test_macos_existing_prefix_and_sdk_shims_are_only_read(self) -> None:
        prefix = self.root / "brew prefix"
        (prefix / "lib/pkgconfig").mkdir(parents=True)
        (prefix / "Library/Homebrew/os/mac/pkgconfig/26").mkdir(parents=True)
        calls = []

        def probe(command, args, **kwargs):
            command = Path(command).stem
            calls.append((command, args))
            output = str(prefix) + "\n" if command == "brew" else "26.0\n" if command == "xcrun" else ""
            return subprocess.CompletedProcess([command, *args], 0, output, "")

        for tool in ("brew", "xcrun"):
            shim = prefix / (tool + (".exe" if os.name == "nt" else ""))
            shim.write_bytes(b"fixture")
            shim.chmod(0o755)
        with attribute(tectonic, "run_command", probe), temporary_mapping(os.environ, {"PATH": str(prefix)}):
            with attribute(os, "defpath", str(self.root / "empty search path")):
                discover_environment(environment={}, system="Darwin", prefixes=(prefix,))
            assert [name for name, _ in calls] == ["pkg-config"] * 5
            calls.clear()
            environment = discover_environment(environment={"PATH": str(prefix)}, system="Darwin", prefixes=(prefix,))
        assert str(prefix / "lib/pkgconfig") in environment["PKG_CONFIG_PATH"].split(os.pathsep)
        assert str(prefix / "Library/Homebrew/os/mac/pkgconfig/26") in environment["PKG_CONFIG_PATH"].split(os.pathsep)
        assert [command for command, _ in calls] == ["brew", "xcrun"] + ["pkg-config"] * 5
        assert not any("install" in args for _, args in calls)
