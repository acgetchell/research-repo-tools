"""Toolchain contracts repeated against isolated wheel and sdist installations."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import override
from unittest.mock import patch

from research_repo_tools import (
    archives,
    cli,
    config,
    files,
    prebuilt_tools,
    process,
    python_adoption,
    python_baseline,
    release_interfaces,
    release_runtime,
    release_validation,
    toolchain,
    toolchain_clean,
    toolchain_upgrade,
)
from research_repo_tools.toolchain_clean import apply_clean, plan_clean
from research_repo_tools.toolchain_config import CargoTool, RustToolchain, Toolchain, load


class TestToolchainConsumer(unittest.TestCase):
    def test_isolated_release_runtime_filters_before_probe_and_preserves_dispatch(self):
        with tempfile.TemporaryDirectory(prefix="release runtime café ") as directory:
            parent = Path(directory).resolve()
            root = parent / "observed checkout"
            checked_bin = root / ".venv" / ("Scripts" if os.name == "nt" else "bin")
            checked_bin.mkdir(parents=True)
            uv = process.resolve_executable("uv")
            gh = process.resolve_executable("gh")
            version = process.run_command(uv, ["--version"], cwd=parent).stdout.split()[1]
            (root / "pyproject.toml").write_bytes(f'[tool.uv]\nrequired-version="=={version}"\n'.encode())
            (root / ".python-version").write_bytes(b"3.15\n")
            for name in ("uv", "gh", "python", "git"):
                checked = checked_bin / (name + (".exe" if os.name == "nt" else ""))
                checked.write_bytes(b"must never execute\n")
                checked.chmod(0o755)
            (root / "sitecustomize.py").write_bytes(b'raise RuntimeError("checkout startup executed")\n')
            legitimate = parent / "external tools"
            legitimate.mkdir()
            bad_entries = [checked_bin, checked_bin / ".." / checked_bin.name, Path(".")]
            alias = parent / "aliased checkout"
            if os.name == "nt":
                process.run_command("cmd", ["/d", "/c", "mklink", "/J", str(alias), str(root)], cwd=parent)
            else:
                alias.symlink_to(root, target_is_directory=True)
            bad_entries.append(alias / checked_bin.relative_to(root))
            environment = {
                "PATH": os.pathsep.join([*map(str, bad_entries), "", str(legitimate), os.environ["PATH"]]),
                "PYTHONPATH": str(root),
                "RESEARCH_REPO_TOOLS_HOME": str(parent / "managed tools"),
                "GITHUB_OUTPUT": str(parent / "actions output"),
                "GITHUB_RUN_ID": "123",
                "GITHUB_RUN_ATTEMPT": "2",
            }
            isolated = SimpleNamespace(flags=SimpleNamespace(isolated=1), executable=sys.executable, prefix=sys.prefix, platform=sys.platform)
            checkout = root / ".venv" / ".."
            output = parent / "result output"

            def dispatch(args, settings):
                paths = os.environ["PATH"].split(os.pathsep)
                self.assertIn(str(legitimate), paths)
                self.assertTrue(all(Path(entry).is_absolute() and not Path(entry).resolve().is_relative_to(root) for entry in paths))
                self.assertNotIn("PYTHONPATH", os.environ)
                self.assertEqual(release_validation._GH_EXECUTABLE.get(), str(gh))
                self.assertEqual(os.environ["GITHUB_RUN_ID"], "123")
                self.assertEqual(os.environ["GITHUB_RUN_ATTEMPT"], "2")
                self.assertEqual(os.environ["GITHUB_OUTPUT"], str(parent / "actions output"))
                self.assertEqual(settings.root, root)
                self.assertEqual(args.checkout, checkout)
                self.assertEqual(args.output, output)
                self.assertEqual(args.commit, "a" * 40)
                self.assertEqual(args.configuration, "config with spaces.toml")
                return 19

            with (
                patch.dict(os.environ, environment),
                patch.object(release_runtime, "sys", isolated),
                patch.object(toolchain.Runtime, "environment", side_effect=AssertionError("ordinary runtime must not probe checkout Python")),
                patch.object(toolchain, "_probe", wraps=toolchain._probe) as probe,
                patch.object(release_interfaces, "run", side_effect=dispatch),
            ):
                self.assertEqual(
                    cli.main(
                        [
                            "--root",
                            str(root),
                            "release",
                            "--isolated-runtime",
                            "evidence",
                            "verify",
                            "config with spaces.toml",
                            "--checkout",
                            str(checkout),
                            "--commit",
                            "a" * 40,
                            "--version",
                            "1.2.3",
                            "--output",
                            str(output),
                        ]
                    ),
                    19,
                )
                self.assertEqual(Path(probe.call_args.args[0]).resolve(), uv.resolve())
                self.assertFalse(probe.call_args.kwargs["cwd"].is_relative_to(root))
                self.assertNotIn("PYTHONPATH", probe.call_args.kwargs["env"])
                self.assertEqual(os.environ["PATH"], environment["PATH"])
                self.assertEqual(os.environ["PYTHONPATH"], str(root))
                self.assertEqual(release_validation._GH_EXECUTABLE.get(), "gh")
                probe.reset_mock()
                with (
                    patch.dict(os.environ, {"UV_PYTHON_INSTALL_DIR": str(root / ".venv")}),
                    self.assertRaisesRegex(ValueError, "UV_PYTHON_INSTALL_DIR must be an absolute managed location outside"),
                    release_runtime.isolated_release_runtime(config.load(root=root)),
                ):
                    self.fail("unsafe runtime must never dispatch")
                probe.assert_not_called()

    def test_cargo_build_cache_reuses_compilation_without_reusing_installations(self):
        with tempfile.TemporaryDirectory(prefix="cargo cache café ") as directory:
            root = Path(directory).resolve()
            build_home = root / "shared build"
            ready = toolchain.Status("fixture", "", "", "fixture", True)
            commands = []
            for index, (host, channel, version) in enumerate(
                (
                    ("x86_64-pc-windows-msvc", "1.98.0", "2.14.1"),
                    ("x86_64-pc-windows-msvc", "1.98.0", "2.14.2"),
                    ("aarch64-apple-darwin", "1.98.0", "2.14.2"),
                    ("x86_64-pc-windows-msvc", "1.99.0", "2.14.2"),
                )
            ):
                with (
                    patch.dict(os.environ, {"RESEARCH_REPO_TOOLS_HOME": str(root / str(index)), "RESEARCH_REPO_TOOLS_CARGO_BUILD_HOME": str(build_home)}),
                    patch.object(toolchain, "host_target", return_value=host),
                    patch.object(toolchain, "_probe", return_value=ready),
                ):
                    tool = CargoTool("git-cliff", version, "git-cliff", ("--version",))
                    runtime = toolchain.Runtime(Toolchain(root, "0.13.6", "3.15", RustToolchain(channel, (), (), "minimal"), (tool,)))
                    with (
                        patch.object(runtime, "uv_status", return_value=ready),
                        patch.object(runtime, "python_status", return_value=ready),
                        patch.object(runtime, "shell_status", return_value=ready),
                        patch.object(runtime, "rust_statuses", return_value=[ready]),
                        patch.object(runtime, "cargo_status", side_effect=[replace(ready, ok=False), ready]),
                        patch.object(runtime, "_install") as install,
                    ):
                        runtime.sync()
                    args = install.call_args.args[1]
                    self.assertIn("--locked", args)
                    self.assertIn(f"={version}", args)
                    commands.append(args)
            targets = [args[args.index("--target-dir") + 1] for args in commands]
            self.assertEqual(targets[0], targets[1])
            self.assertEqual(len(set(targets)), 3)
            self.assertTrue(all(Path(target).is_relative_to(build_home) for target in targets))
            self.assertEqual(len({args[args.index("--root") + 1] for args in commands}), 4)
            self.assertFalse(build_home.exists(), "inspection or command planning created a cache")

    def test_cargo_build_cache_override_requires_an_absolute_path(self):
        with patch.dict(os.environ, {"RESEARCH_REPO_TOOLS_CARGO_BUILD_HOME": "relative-cache"}):
            with self.assertRaisesRegex(ValueError, "CARGO_BUILD_HOME must be absolute"):
                toolchain.Runtime(Toolchain(Path.cwd(), "0.13.6", "3.15", None, ()))

    def test_adoption_plan_snapshots_mutable_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            originals = [["pyproject.toml", b"original\r\n"]]
            replacements = [["pyproject.toml", b"candidate\n"]]
            inventory = ["pyproject.toml"]
            groups = ["notebooks"]
            plan = python_adoption.PythonAdoptionPlan(
                root,
                python_baseline.baseline(),
                originals,  # ty: ignore[invalid-argument-type] Exercise an untyped caller's mutable input.
                inventory,  # ty: ignore[invalid-argument-type] Exercise an untyped caller's mutable input.
                replacements,  # ty: ignore[invalid-argument-type] Exercise an untyped caller's mutable input.
                Toolchain(root, "0.13.0", "3.15", None, ()),
                groups,  # ty: ignore[invalid-argument-type] Exercise an untyped caller's mutable input.
                "notebooks",
            )
            originals[0][1] = b"changed source"
            replacements[0][0] = "another.toml"
            inventory.clear()
            groups.clear()
            self.assertEqual(plan.originals, (("pyproject.toml", b"original\r\n"),))
            self.assertEqual(plan.replacements, (("pyproject.toml", b"candidate\n"),))
            self.assertEqual(plan.inventory, ("pyproject.toml",))
            self.assertEqual(plan.groups, ("notebooks",))
            self.assertEqual(plan.changed_paths, ("pyproject.toml",))

    def test_adoption_plan_rejects_uncaptured_or_unsafe_replacements(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = python_adoption.PythonAdoptionPlan(
                root,
                python_baseline.baseline(),
                (("pyproject.toml", b"original"),),
                ("pyproject.toml",),
                (("pyproject.toml", b"candidate"),),
                Toolchain(root, "0.13.0", "3.15", None, ()),
                (),
                None,
            )
            for updates in (
                {"replacements": (("unobserved.toml", b"candidate"),)},
                {"replacements": (("../outside.toml", b"candidate"),)},
                {"replacements": (("C:/outside.toml", b"candidate"),)},
                {"replacements": (("pyproject.toml", b"one"), ("PYPROJECT.TOML", b"two"))},
                {"replacements": (("pyproject.toml", None),)},
                {"originals": (("pyproject.toml", None),)},
                {"inventory": ("unobserved.toml",)},
                {"notebook_group": "notebooks"},
                {"tools": replace(plan.tools, root=root / "another")},
            ):
                with self.subTest(updates=updates), self.assertRaises(ValueError):
                    replace(plan, **updates)

    def test_binary_release_rejects_ambiguous_draft_status(self):
        payload = b'{"draft":true,"draft":false,"prerelease":false,"tag_name":"v1.0.0"}'
        with patch.object(prebuilt_tools.urllib.request, "urlopen", return_value=io.BytesIO(payload)):
            with self.assertRaisesRegex(ValueError, "duplicate"):
                prebuilt_tools.release_metadata("gitleaks", "latest")

    def test_registry_rejects_ambiguous_or_nonfinite_release_metadata(self):
        for payload in (
            b'{"name":"git-cliff","vers":"3.0.0","yanked":true,"yanked":false}',
            b'{"name":"git-cliff","vers":"3.0.0","yanked":false,"unknown":NaN}',
            b"[" * 2000 + b"0" + b"]" * 2000,
        ):
            with self.subTest(payload=payload[:80]):
                with patch.object(toolchain_upgrade.urllib.request, "urlopen", return_value=io.BytesIO(payload)):
                    with self.assertRaises(ValueError):
                        toolchain_upgrade.latest_stable("git-cliff")

    def test_registry_accepts_unicode_separators_in_future_fields(self):
        payload = '{"name":"git-cliff","vers":"3.0.0","yanked":false,"future":"before\u2028after"}\n'.encode()
        with patch.object(toolchain_upgrade.urllib.request, "urlopen", return_value=io.BytesIO(payload)):
            self.assertEqual(toolchain_upgrade.latest_stable("git-cliff"), "3.0.0")

    def test_adoption_preserves_unicode_prose_and_removes_only_real_target_mirrors(self):
        authority = python_baseline.baseline()
        for separator in ("\x85", "\u2028", "\u2029"):
            for newline in ("\n", "\r\n"):
                with self.subTest(separator=separator, newline=newline), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory).resolve()
                    prose = f'a{separator}b{separator}c{separator}d\ntarget-version = "py313"\npython-version = "3.13"\n'
                    prefix = f'note = """{prose}"""\n'
                    source = (
                        prefix
                        + '[project]\nname="consumer"\nversion="1.0.0"\nrequires-python=">=3.13"\n'
                        + '[tool.uv]\npackage=false\nrequired-version="==0.12.19"\n'
                        + '[dependency-groups]\ntooling=["research-repo-tools==0.1.6"]\n'
                        + "[tool.research-repo-tools.toolchain]\ninherit-python=true\n"
                        + '[tool.ruff]\ntarget-version = "py313"\nline-length=100\n'
                        + '[tool.ty.environment]\npython-version = "3.13"\n'
                    ).replace("\n", newline)
                    (root / "pyproject.toml").write_bytes(source.encode())
                    (root / ".python-version").write_bytes(b"3.13\n")
                    before = {path.name: path.read_bytes() for path in root.iterdir()}

                    def execute(_command, args, *, cwd, **_kwargs):
                        if args[0] == "lock":
                            (cwd / "uv.lock").write_bytes(b"candidate lock\n")
                        return subprocess.CompletedProcess([], 0, "", "")

                    with (
                        patch.object(python_adoption, "select_files", return_value=tuple(before)),
                        patch.object(python_adoption, "get_safe_executable", return_value="mock-uv"),
                        patch.object(toolchain.Runtime, "uv_status", return_value=toolchain.Status("uv", "0.12.19", "0.12.19", "mock-uv", True)),
                        patch.object(python_adoption, "run_safe_command", side_effect=execute),
                    ):
                        plan = python_adoption.plan_python_adoption(config.load(root=root))
                    self.assertEqual({path.name: path.read_bytes() for path in root.iterdir()}, before)
                    candidate = dict(plan.replacements)["pyproject.toml"].decode()
                    self.assertTrue(candidate.startswith(prefix.replace("\n", newline)))
                    document = tomllib.loads(candidate)
                    self.assertEqual(document["note"], prose)
                    self.assertEqual(document["tool"]["ruff"], {"line-length": 100})
                    self.assertEqual(document["tool"]["ty"]["environment"], {})
                    self.assertEqual(document["dependency-groups"]["tooling"], [f"research-repo-tools=={authority.package_version}"])

    def test_adoption_interrupts_preserve_original_environment_or_report_recovery(self):
        for phase in ("backup", "restore-before", "restore-after"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory(prefix="adoption interrupt ") as directory:
                root = Path(directory).resolve()
                manifest = root / "pyproject.toml"
                manifest.write_bytes(b"original declarations\r\n")
                environment = root / ".venv"
                environment.mkdir()
                original = b"previous interpreter\r\n\xff"
                (environment / "pyvenv.cfg").write_bytes(original)
                plan = python_adoption.PythonAdoptionPlan(
                    root,
                    python_baseline.baseline(),
                    ((manifest.name, manifest.read_bytes()),),
                    (manifest.name,),
                    ((manifest.name, b"candidate declarations\n"),),
                    Toolchain(root, "0.13.0", "3.15", None, ()),
                    (),
                    None,
                )
                interrupt = KeyboardInterrupt("environment rename interrupted")
                failure = OSError("environment synchronization failed")
                rename = Path.rename

                def interrupted_rename(path, target):
                    restoring = path.name.startswith(".venv.rrt-backup-")
                    if restoring and phase == "restore-before":
                        raise interrupt
                    result = rename(path, target)
                    if (path == environment and phase == "backup") or (restoring and phase == "restore-after"):
                        raise interrupt
                    return result

                def failed_sync(*_args, **_kwargs):
                    environment.mkdir()
                    (environment / "partial").write_bytes(b"failed candidate")
                    raise failure

                with (
                    patch.object(python_adoption, "select_files", return_value=plan.inventory),
                    patch.object(python_adoption, "get_safe_executable", return_value="mock-uv"),
                    patch.object(toolchain.Runtime, "sync"),
                    patch.object(toolchain.Runtime, "environment", return_value={}),
                    patch.object(python_adoption, "_sync", side_effect=failed_sync),
                    patch.object(Path, "rename", interrupted_rename),
                    self.assertRaises(BaseException) as caught,
                ):
                    python_adoption.apply_python_adoption(plan)
                self.assertEqual(manifest.read_bytes(), b"original declarations\r\n")
                backups = list(root.glob(".venv.rrt-backup-*"))
                if phase == "restore-before":
                    assert isinstance(caught.exception, BaseExceptionGroup)
                    self.assertIs(caught.exception.exceptions[0], failure)
                    recovery = caught.exception.exceptions[1]
                    assert isinstance(recovery, files.RecoveryError)
                    assert recovery.backup is not None
                    self.assertIs(recovery.__cause__, interrupt)
                    self.assertEqual(backups, [recovery.backup])
                    self.assertEqual((recovery.backup / "pyvenv.cfg").read_bytes(), original)
                    self.assertFalse(environment.exists())
                else:
                    self.assertIs(caught.exception, interrupt if phase == "backup" else failure)
                    self.assertEqual((environment / "pyvenv.cfg").read_bytes(), original)
                    self.assertEqual(backups, [])
                self.assertEqual(sorted(path.name for path in root.iterdir()), [".venv" if not backups else backups[0].name, manifest.name])

    def test_adoption_keeps_helper_permissions_and_refuses_linked_environment(self):
        with tempfile.TemporaryDirectory(prefix="adoption consumer ") as directory:
            root = Path(directory).resolve()
            authority = python_baseline.baseline()
            (root / "pyproject.toml").write_bytes(
                (
                    '[project]\nname="consumer"\nversion="1.0.0"\nrequires-python=">=3.13"\n'
                    '[tool.uv]\npackage=true\nrequired-version="==0.12.19"\n'
                    f'[dependency-groups]\ntooling=["research-repo-tools=={authority.package_version}"]\n'
                    "[tool.research-repo-tools.toolchain]\ninherit-python=true\n"
                    "[tool.uv.dependency-groups]"
                ).encode()
            )
            (root / ".python-version").write_bytes(b"3.13\r\n")
            helper = root / "build-helper"
            helper.write_bytes(b"#!/bin/sh\nexit 0\n")
            helper.chmod(0o755)
            inventory = (".python-version", "build-helper", "pyproject.toml")
            before = {name: (root / name).read_bytes() for name in inventory}

            def execute(_command, args, *, cwd, **_kwargs):
                if args[0] == "lock":
                    self.assertEqual((cwd / helper.name).stat().st_mode & 0o111, helper.stat().st_mode & 0o111)
                    self.assertEqual((cwd / helper.name).read_bytes(), helper.read_bytes())
                    (cwd / "uv.lock").write_bytes(b"candidate lock\n")
                return subprocess.CompletedProcess([], 0, "", "")

            with (
                patch.object(python_adoption, "select_files", return_value=inventory),
                patch.object(python_adoption, "get_safe_executable", return_value="mock-uv"),
                patch.object(toolchain.Runtime, "uv_status", return_value=toolchain.Status("uv", "0.12.19", "0.12.19", "mock-uv", True)),
                patch.object(python_adoption, "run_safe_command", side_effect=execute) as runner,
            ):
                plan = python_adoption.plan_python_adoption(config.load(root=root))
                other = root / "external environment"
                other.mkdir()
                (other / "pyvenv.cfg").write_bytes(b"external environment\r\n")
                environment = root / ".venv"
                if os.name == "nt":
                    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(environment), str(other)], capture_output=True, check=True)
                    self.assertTrue(environment.is_junction())
                else:
                    environment.symlink_to(other, target_is_directory=True)
                    self.assertTrue(environment.is_symlink())
                self.assertEqual(environment.resolve(), other)
                runner.reset_mock()
                with self.assertRaisesRegex(ValueError, "regular project virtual environment"):
                    python_adoption.apply_python_adoption(plan)
                runner.assert_not_called()
            self.assertEqual(before, {name: (root / name).read_bytes() for name in inventory})
            self.assertEqual((other / "pyvenv.cfg").read_bytes(), b"external environment\r\n")
            self.assertFalse((root / "uv.lock").exists())

    def test_relative_retention_root_uses_consumer_root(self):
        with tempfile.TemporaryDirectory(prefix="retention roots ") as directory:
            root = Path(directory).resolve()
            consumer = root / "consumer"
            retained = root / "retained"
            for path, version in ((consumer, "2.14.1"), (retained, "2.13.0")):
                path.mkdir()
                (path / "pyproject.toml").write_bytes(
                    (f'[tool.uv]\nrequired-version="==0.12.19"\n[tool.research-repo-tools.toolchain.cargo]\ngit-cliff="{version}"\n').encode()
                )
                (path / ".python-version").write_bytes(b"3.15\r\n")
                (path / "rust-toolchain.toml").write_bytes(b'[toolchain]\nchannel="1.98.0"\n')
            with patch.dict(os.environ, {"RESEARCH_REPO_TOOLS_HOME": str(root / "managed")}):
                settings = config.load(root=consumer)
                runtime = toolchain.Runtime(load(settings))
                obsolete = runtime.cargo_root(runtime.plan.cargo[0]).with_name("2.13.0")
                obsolete.mkdir(parents=True)
                self.assertEqual([item.path for item in plan_clean(settings).removals], [obsolete])
                self.assertEqual(plan_clean(settings, keep_roots=(Path("../retained"),)).removals, ())
                self.assertEqual(cli.main(["--root", str(consumer), "toolchain", "clean", "--keep-root", "../retained", "--apply"]), 0)
                self.assertTrue(obsolete.is_dir())

    def test_private_python_alias_removal_preserves_user_store(self):
        with tempfile.TemporaryDirectory(prefix="python cleanup spaces ") as directory:
            root = Path(directory).resolve()
            (root / "pyproject.toml").write_bytes(b'[tool.uv]\nrequired-version="==0.12.19"\n')
            (root / ".python-version").write_bytes(b"3.15\r\n")
            with patch.dict(os.environ, {"RESEARCH_REPO_TOOLS_HOME": str(root / "managed"), "UV_TOOL_DIR": str(root / "tools")}):
                settings = config.load(root=root)
                runtime = toolchain.Runtime(load(settings))
                system = "windows" if "windows" in runtime.host else "macos" if "darwin" in runtime.host else "linux"
                arch = runtime.host.split("-", 1)[0]
                key = f"cpython-3.13.7-{system}-{arch}-none"
                old = runtime.base / "python" / key
                old.mkdir(parents=True)
                (old / "sentinel").write_bytes(b"obsolete private interpreter")
                alias = old.with_name(key.replace("3.13.7", "3.13"))
                if os.name == "nt":
                    subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(old)], capture_output=True, check=True)
                    self.assertTrue(alias.is_junction())
                else:
                    alias.symlink_to(old, target_is_directory=True)
                    self.assertTrue(alias.is_symlink())
                self.assertEqual(alias.resolve(), old)
                user = root / "user Python"
                user.mkdir()
                (user / "sentinel").write_bytes(b"user-owned")
                entry = dict(key=key, version="3.13.7", path=str(alias / "sentinel"), os=system, arch=arch, implementation="cpython", variant="default")

                def inventory(_command, args, **kwargs):
                    if args[:2] == ["python", "list"]:
                        self.assertEqual(kwargs["env"]["UV_PYTHON_INSTALL_DIR"], str(runtime.base / "python"))
                        output = json.dumps([entry])
                    else:
                        self.assertEqual(args[:2], ["tool", "dir"])
                        output = str(root / "tools")
                    return subprocess.CompletedProcess([], 0, output, "")

                with (
                    patch.object(toolchain.Runtime, "uv_status", return_value=toolchain.Status("uv", "0.12.19", "0.12.19", "mock-uv", True)),
                    patch.object(toolchain_clean, "run_safe_command", side_effect=inventory),
                ):
                    preview = plan_clean(settings)
                    self.assertEqual([entry.path for entry in preview.removals], [alias, old])
                    apply_clean(preview, settings)
                self.assertFalse(alias.exists() or alias.is_symlink() or alias.is_junction())
                self.assertFalse(old.exists())
                self.assertEqual((user / "sentinel").read_bytes(), b"user-owned")

    def test_preview_and_apply_keep_current_and_unowned_installations(self):
        with tempfile.TemporaryDirectory(prefix="cleanup consumer spaces ") as directory:
            root = Path(directory).resolve()
            (root / "pyproject.toml").write_bytes(
                b'[tool.uv]\nrequired-version="==0.12.19"\n'
                b'[tool.research-repo-tools.toolchain.cargo]\ngit-cliff="2.14.1"\n'
                b'[tool.research-repo-tools.toolchain.binaries]\ngitleaks="8.30.1"\n'
            )
            (root / ".python-version").write_bytes(b"3.15\r\n")
            (root / "rust-toolchain.toml").write_bytes(b'[toolchain]\r\nchannel="1.98.0"\r\n')
            with patch.dict(os.environ, {"RESEARCH_REPO_TOOLS_HOME": str(root / "managed")}):
                settings = config.load(root=root)
                runtime = toolchain.Runtime(load(settings))
                cargo = runtime.cargo_root(runtime.plan.cargo[0])
                binary = runtime.binary_path(runtime.plan.binaries[0]).parent.parent
                stale = [cargo.with_name("2.13.0"), binary.with_name("8.29.0")]
                retained = [cargo, cargo.with_name("2.15.0"), binary, root / "user cargo", runtime.base / "unknown"]
                for path in [*stale, *retained]:
                    path.mkdir(parents=True)
                    (path / "sentinel").write_bytes(b"owned fixture\r\n")
                preview = plan_clean(settings)
                self.assertEqual({entry.path for entry in preview.removals}, set(stale))
                self.assertTrue(all(path.is_dir() for path in stale))
                self.assertEqual(cli.main(["--root", str(root), "toolchain", "clean"]), 0)
                self.assertTrue(all(path.is_dir() for path in stale))
                apply_clean(preview, settings)
                self.assertTrue(all(not path.exists() for path in stale))
                self.assertTrue(all((path / "sentinel").read_bytes() == b"owned fixture\r\n" for path in retained))
                self.assertEqual(plan_clean(settings).removals, ())


class _SharingViolation(PermissionError):
    winerror = 32


class TestManagedReleaseConsumer(unittest.TestCase):
    """The supported CLI authenticates only metadata and repairs verified caches."""

    @override
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="managed release consumer "))
        self.root = Path(directory).resolve()
        (self.root / "pyproject.toml").write_bytes(
            b'[tool.uv]\nrequired-version="==0.12.19"\n[tool.research-repo-tools.toolchain.binaries]\nosv-scanner="2.6.0"\n'
        )
        (self.root / ".python-version").write_bytes(b"3.15\n")
        self.originals = {path: path.read_bytes() for path in self.root.iterdir()}
        self.enterContext(
            patch.dict(os.environ, {"RESEARCH_REPO_TOOLS_HOME": str(self.root / "managed"), "GITHUB_TOKEN": "synthetic-github", "GH_TOKEN": "synthetic-gh"})
        )
        runtime = toolchain.Runtime(load(config.load(root=self.root)))
        tool = runtime.plan.binaries[0]
        self.target = runtime.binary_path(tool)
        self.payload = b"checksum-verified synthetic scanner"
        asset = prebuilt_tools.asset_name(tool, runtime.host)
        self.url = f"https://github.com/google/osv-scanner/releases/download/v2.6.0/{asset}"
        self.metadata = {
            "draft": False,
            "prerelease": False,
            "tag_name": "v2.6.0",
            "assets": [{"name": asset, "digest": "sha256:" + hashlib.sha256(self.payload).hexdigest(), "browser_download_url": self.url}],
        }
        self.failure = None
        self.requests = []
        self.downloads = []
        self.probes = []

        def metadata(request, *, timeout):
            self.assertEqual(request.full_url, "https://api.github.com/repos/google/osv-scanner/releases/tags/v2.6.0")
            self.assertEqual(request.get_header("Authorization"), "Bearer synthetic-github")
            self.requests.append(request.full_url)
            if self.failure == "metadata":
                raise urllib.error.URLError("synthetic-github and synthetic-gh denied")
            return io.BytesIO(json.dumps(self.metadata).encode("utf-8"))

        class AssetResponse(io.BytesIO):
            def geturl(response):
                return self.url

        class AssetOpener:
            def open(opener, url, *, timeout):
                self.assertEqual(url, self.url)  # Asset downloads carry no authenticated Request.
                self.downloads.append(url)
                return AssetResponse(b"damaged transfer" if self.failure == "checksum" else self.payload)

        def probe(command, args, *, cwd, env, **kwargs):
            self.assertEqual(args, ["--version"])
            self.probes.append(Path(command))
            if self.failure == "sharing" and len(self.probes) == 1:
                raise _SharingViolation("staged executable is in use")
            if self.failure == "probe":
                raise subprocess.CalledProcessError(19, [command, *args], stderr="synthetic-github and synthetic-gh probe failure")
            code = (
                "import os, pathlib, sys; "
                "assert 'GITHUB_TOKEN' not in os.environ and 'GH_TOKEN' not in os.environ; "
                "version = '2.6.0' if pathlib.Path(sys.argv[1]).read_bytes() == b'checksum-verified synthetic scanner' else '0.0.0'; "
                "print('osv-scanner version: ' + version)"
            )
            return process.run_command(sys.executable, ["-I", "-X", "utf8", "-c", code, command], cwd=cwd, env=env)

        self.enterContext(patch.object(prebuilt_tools.urllib.request, "urlopen", side_effect=metadata))
        self.enterContext(patch.object(archives.urllib.request, "build_opener", return_value=AssetOpener()))
        self.enterContext(patch.object(prebuilt_tools, "run_safe_command", side_effect=probe))
        # Binary-only sync must work even when ordinary tools are unavailable.
        for name in ("sync", "inspect", "uv_status", "python_status"):
            self.enterContext(patch.object(toolchain.Runtime, name, side_effect=AssertionError(f"binary sync called {name}")))

    def invoke(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = cli.main(["--root", str(self.root), "toolchain", "sync-binaries"])
        self.assertEqual({path: path.read_bytes() for path in self.originals}, self.originals)
        self.assertFalse((self.root / ".venv").exists())
        self.assertEqual(os.environ["GITHUB_TOKEN"], "synthetic-github")
        self.assertEqual(os.environ["GH_TOKEN"], "synthetic-gh")
        self.assertNotIn("synthetic-github", stdout.getvalue() + stderr.getvalue())
        self.assertNotIn("synthetic-gh", stdout.getvalue() + stderr.getvalue())
        return status, stdout.getvalue(), stderr.getvalue()

    def test_cold_warm_and_damaged_caches_use_exact_pins_and_credential_free_children(self):
        self.assertEqual(self.invoke()[0], 0)
        self.assertEqual(self.target.read_bytes(), self.payload)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self.downloads), 1)
        self.assertEqual(len(self.probes), 2)  # Staged candidate, then published file.
        self.assertEqual(self.invoke()[0], 0)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self.downloads), 1)
        self.assertEqual(self.probes[-1], self.target)
        self.target.write_bytes(b"damaged cached binary")
        self.assertEqual(self.invoke()[0], 0)
        self.assertEqual(self.target.read_bytes(), self.payload)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(len(self.downloads), 2)
        self.assertEqual(len(self.probes), 6)

    def test_sync_recovers_from_a_sharing_violation_at_probe_and_publication(self):
        self.failure = "sharing"
        replace = os.replace
        publications = []

        def replace_with_contention(source, destination):
            if Path(destination) == self.target:
                publications.append(Path(source))
                if len(publications) == 1:
                    if os.name == "nt":
                        # An ordinary Windows reader denies delete sharing during rename.
                        with Path(source).open("rb"):
                            return replace(source, destination)
                    raise _SharingViolation("staged executable is in use")
            return replace(source, destination)

        with patch.object(os, "replace", side_effect=replace_with_contention):
            status, _, stderr = self.invoke()
        self.assertEqual(status, 0, stderr)
        self.assertEqual(self.target.read_bytes(), self.payload)
        self.assertEqual(len(publications), 2)
        self.assertEqual(publications[0], publications[1])
        self.assertEqual(self.probes, [publications[0], publications[0], self.target])
        self.assertEqual(self.downloads, [self.url])

    def test_persistent_lock_and_unrelated_permission_error_preserve_cached_binary(self):
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b"previous cached binary")
        replace = os.replace
        for error in (_SharingViolation("persistent lock"), PermissionError("access denied")):
            with self.subTest(error=error):
                attempts = []

                def fail_publication(source, destination):
                    if Path(destination) == self.target:
                        attempts.append(source)
                        self.assertLess(len(attempts), 20, "unbounded publication retries")
                        raise error
                    return replace(source, destination)

                with patch.object(os, "replace", side_effect=fail_publication), patch("time.sleep"):
                    status, _, stderr = self.invoke()
                self.assertEqual(status, 1)
                self.assertIn(str(error), stderr)
                self.assertEqual(self.target.read_bytes(), b"previous cached binary")
                self.assertEqual(list(self.target.parent.iterdir()), [self.target])
                if isinstance(error, _SharingViolation):
                    self.assertGreater(len(attempts), 1)
                else:
                    self.assertEqual(len(attempts), 1)

    def test_lookup_checksum_and_probe_failures_preserve_cache_and_redact_diagnostics(self):
        self.target.parent.mkdir(parents=True)
        for failure, expected in (("metadata", "lookup failed"), ("checksum", "does not match its recorded SHA-256 digest"), ("probe", "exit status 19")):
            with self.subTest(failure=failure):
                self.failure = failure
                self.target.write_bytes(b"previous cached binary")
                self.probes.clear()
                status, stdout, stderr = self.invoke()
                self.assertEqual(status, 1)
                self.assertEqual(stdout, "")
                self.assertIn(expected, stderr)
                if failure in {"metadata", "probe"}:
                    self.assertIn("[REDACTED]", stderr)
                self.assertEqual(self.target.read_bytes(), b"previous cached binary")
                self.assertEqual(list(self.target.parent.iterdir()), [self.target])
                if failure in {"metadata", "checksum"}:
                    self.assertEqual(self.probes, [self.target])
        self.failure = None
        self.assertEqual(self.invoke()[0], 0)
        self.assertEqual(self.target.read_bytes(), self.payload)


if __name__ == "__main__":
    unittest.main()
