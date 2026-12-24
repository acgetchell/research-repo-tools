"""Toolchain contracts repeated against isolated wheel and sdist installations."""

import hashlib
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_repo_tools import (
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
from tests.doubles import Recorder, attribute, raises, returns, scripted, substitute, temporary_mapping
from tests.fixtures import FIXTURES, http_response, link_directory


class TestToolchainConsumer:
    def test_failed_tool_downloads_close_the_response_and_keep_the_http_status(self, tmp_path, subtests):
        runtime = toolchain.Runtime(Toolchain(tmp_path, "0.13.13", "3.15", None, ()))
        for fetch in (lambda: toolchain_upgrade.latest_stable("git-cliff"), runtime._install_rustup):
            response = io.BytesIO(b"unavailable")
            failure = urllib.error.HTTPError("https://example.invalid/", 503, "unavailable", Message(), response)
            with subtests.test(fetch=fetch), substitute("urllib.request.OpenerDirector.open", raises(failure)):
                with pytest.raises(urllib.error.HTTPError) as caught:
                    fetch()
                assert caught.value is failure
                assert response.closed

    def test_external_tool_status_uses_the_project_relative_search_path(self, tmp_path):
        runtime = toolchain.Runtime(Toolchain(tmp_path, "0.13.13", "3.15", None, ()))
        directory = tmp_path / "project tools"
        directory.mkdir()
        executables = {}
        for name in ("uv", "sh"):
            binary = directory / (name + (".exe" if os.name == "nt" else ""))
            binary.touch(mode=0o755)
            executables[name] = binary

        def run(command, args, *, cwd, env, timeout):
            expected = executables["uv"] if args == ["--version"] else executables["sh"]
            assert args in (["--version"], ["-cu", ":"])
            assert cwd == tmp_path and Path(command).is_absolute() and Path(command).samefile(expected)
            output = "uv 0.13.13\n" if args == ["--version"] else ""
            return subprocess.CompletedProcess([command, *args], 0, output, "")

        with temporary_mapping(os.environ, {"PATH": directory.name}), attribute(toolchain, "run_safe_command", run):
            uv, shell = runtime.uv_status(), runtime.shell_status()
        assert uv.ok and Path(uv.path).samefile(executables["uv"])
        assert shell.ok and Path(shell.path).samefile(executables["sh"])

    @pytest.mark.parametrize("json_output", [False, True])
    def test_report_preserves_failure_from_one_shot_statuses(self, json_output):
        statuses = (toolchain.Status("probe", "2", "1", "", False), toolchain.Status("other", "2", "2", "", True))
        output = io.StringIO()
        assert not toolchain.report(iter(statuses), json_output=json_output, stream=output)
        if json_output:
            assert [(row["name"], row["ok"]) for row in json.loads(output.getvalue())] == [("probe", False), ("other", True)]
        else:
            assert "FAIL probe" in output.getvalue() and "OK other" in output.getvalue()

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
            shutil.copyfile(FIXTURES / "must_not_run.py", root / "sitecustomize.py")
            legitimate = parent / "external tools"
            legitimate.mkdir()
            bad_entries = [checked_bin, checked_bin / ".." / checked_bin.name, Path(".")]
            alias = parent / "aliased checkout"
            link_directory(alias, root)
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
                assert str(legitimate) in paths
                assert all(Path(entry).is_absolute() and not Path(entry).resolve().is_relative_to(root) for entry in paths)
                assert "PYTHONPATH" not in os.environ
                assert release_validation._GH_EXECUTABLE.get() == str(gh)
                assert os.environ["GITHUB_RUN_ID"] == "123"
                assert os.environ["GITHUB_RUN_ATTEMPT"] == "2"
                assert os.environ["GITHUB_OUTPUT"] == str(parent / "actions output")
                assert settings.root == root
                assert args.checkout == checkout
                assert args.output == output
                assert args.commit == "a" * 40
                assert args.configuration == "config with spaces.toml"
                return 19

            with (
                temporary_mapping(os.environ, environment),
                attribute(release_runtime, "sys", isolated),
                attribute(toolchain.Runtime, "environment", raises(AssertionError("ordinary runtime must not probe checkout Python"))),
                attribute(toolchain, "_probe", Recorder(toolchain._probe)) as probe,
                attribute(release_interfaces, "run", dispatch),
            ):
                assert (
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
                    )
                    == 19
                )
                assert Path(probe.calls[-1].args[0]).resolve() == uv.resolve()
                assert not probe.calls[-1].kwargs["cwd"].is_relative_to(root)
                assert "PYTHONPATH" not in probe.calls[-1].kwargs["env"]
                assert os.environ["PATH"] == environment["PATH"]
                assert os.environ["PYTHONPATH"] == str(root)
                assert release_validation._GH_EXECUTABLE.get() == "gh"
                probe.calls.clear()
                with (
                    temporary_mapping(os.environ, {"UV_PYTHON_INSTALL_DIR": str(root / ".venv")}),
                    pytest.raises(ValueError, match="UV_PYTHON_INSTALL_DIR must be an absolute managed location outside"),
                    release_runtime.isolated_release_runtime(config.load(root=root)),
                ):
                    pytest.fail("unsafe runtime must never dispatch")
                assert not probe.calls

    def test_cargo_build_cache_reuses_compilation_without_reusing_installations(self, monkeypatch):
        monkeypatch.setenv("CARGO_INSTALL_PROFILE", "dev")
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
                    temporary_mapping(
                        os.environ, {"RESEARCH_REPO_TOOLS_HOME": str(root / str(index)), "RESEARCH_REPO_TOOLS_CARGO_BUILD_HOME": str(build_home)}
                    ),
                    attribute(toolchain, "host_target", returns(host)),
                    attribute(toolchain, "_probe", returns(ready)),
                ):
                    tool = CargoTool("git-cliff", version, "git-cliff", ("--version",))
                    runtime = toolchain.Runtime(Toolchain(root, "0.13.6", "3.15", RustToolchain(channel, (), (), "minimal"), (tool,)))
                    with (
                        attribute(runtime, "uv_status", returns(ready)),
                        attribute(runtime, "python_status", returns(ready)),
                        attribute(runtime, "shell_status", returns(ready)),
                        attribute(runtime, "rust_statuses", returns([ready])),
                        attribute(runtime, "cargo_status", scripted([replace(ready, ok=False), ready])),
                        attribute(runtime, "_install", Recorder()) as install,
                    ):
                        runtime.sync()
                    args = install.calls[-1].args[1]
                    assert "--locked" in args
                    assert args[args.index("--profile") + 1] == "release"
                    assert f"={version}" in args
                    commands.append(args)
            targets = [args[args.index("--target-dir") + 1] for args in commands]
            assert targets[0] == targets[1]
            assert len(set(targets)) == 3
            assert all(Path(target).is_relative_to(build_home) for target in targets)
            assert len({args[args.index("--root") + 1] for args in commands}) == 4
            assert not build_home.exists(), "inspection or command planning created a cache"

    def test_cargo_build_cache_override_requires_an_absolute_path(self):
        with temporary_mapping(os.environ, {"RESEARCH_REPO_TOOLS_CARGO_BUILD_HOME": "relative-cache"}):
            with pytest.raises(ValueError, match="CARGO_BUILD_HOME must be absolute"):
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
            assert plan.originals == (("pyproject.toml", b"original\r\n"),)
            assert plan.replacements == (("pyproject.toml", b"candidate\n"),)
            assert plan.inventory == ("pyproject.toml",)
            assert plan.groups == ("notebooks",)
            assert plan.changed_paths == ("pyproject.toml",)

    def test_adoption_plan_rejects_uncaptured_or_unsafe_replacements(self, subtests):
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
                with subtests.test(updates=updates), pytest.raises(ValueError):
                    replace(plan, **updates)

    def test_adoption_snapshot_rejects_portable_aliases_and_file_directory_overlaps(self, subtests):
        root = Path.cwd()
        original = "café.toml"
        plan = python_adoption.PythonAdoptionPlan(
            root,
            python_baseline.baseline(),
            ((original, b"before"),),
            (original,),
            ((original, b"after"),),
            Toolchain(root, "0.13.0", "3.15", None, ()),
            (),
            None,
        )
        for name, reason in (("CAFE\u0301.toml", "duplicate"), ("cafe\u0301.toml/child", "overlapping")):
            with subtests.test(name=name), pytest.raises(ValueError, match=reason):
                replace(
                    plan, originals=((name, b"copy"), *plan.originals), inventory=(*plan.inventory, name), replacements=(*plan.replacements, (name, b"new"))
                )
        assert plan.changed_paths == (original,)
        assert replace(plan, originals=(*plan.originals, ("other.toml", None))).originals[-1] == ("other.toml", None)

    def test_binary_release_rejects_ambiguous_draft_status(self):
        payload = b'{"draft":true,"draft":false,"prerelease":false,"tag_name":"v1.0.0"}'
        with attribute(prebuilt_tools, "open_https", returns(io.BytesIO(payload))):
            with pytest.raises(ValueError, match="duplicate"):
                prebuilt_tools.release_metadata("gitleaks", "latest")

    @pytest.mark.parametrize(
        "headers",
        [
            b"200 OK\r\nContent-Length: 200",
            b"206 Partial Content\r\nContent-Range: bytes 0-51/200",
        ],
    )
    def test_registry_rejects_partial_index_ending_on_a_complete_record(self, headers):
        record = b'{"name":"git-cliff","vers":"2.14.1","yanked":false}\n'
        response = http_response("https://index.crates.io/gi/t-/git-cliff", b"HTTP/1.1 " + headers + b"\r\n\r\n" + record)
        with substitute("urllib.request.OpenerDirector.open", returns(response)), pytest.raises(ValueError, match="incomplete registry"):
            toolchain_upgrade.latest_stable("git-cliff")
        assert response.closed

    def test_registry_accepts_exact_size_limit_and_rejects_an_extra_byte(self, monkeypatch):
        record = b'{"name":"git-cliff","vers":"2.14.1","yanked":false}\n'
        monkeypatch.setattr(toolchain_upgrade, "INDEX_LIMIT", len(record))
        url = "https://index.crates.io/gi/t-/git-cliff"
        payload = b"HTTP/1.1 200 OK\r\n\r\n" + record
        with substitute("urllib.request.OpenerDirector.open", returns(http_response(url, payload))):
            assert toolchain_upgrade.latest_stable("git-cliff") == "2.14.1"
        with substitute("urllib.request.OpenerDirector.open", returns(http_response(url, payload + b"{"))):
            with pytest.raises(ValueError, match="registry entry for git-cliff exceeds"):
                toolchain_upgrade.latest_stable("git-cliff")

    def test_truncated_chunked_download_reports_an_io_error(self):
        response = http_response("https://index.crates.io/gi/t-/git-cliff", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n8\r\nabc")
        with substitute("urllib.request.OpenerDirector.open", returns(response)), pytest.raises(OSError) as caught:
            toolchain_upgrade.latest_stable("git-cliff")
        assert isinstance(caught.value.__cause__, http.client.IncompleteRead)
        assert response.closed

    def test_registry_rejects_ambiguous_or_nonfinite_release_metadata(self, subtests):
        for payload in (
            b'{"name":"git-cliff","vers":"3.0.0","yanked":true,"yanked":false}',
            b'{"name":"git-cliff","vers":"3.0.0","yanked":false,"unknown":NaN}',
            b"[" * 2000 + b"0" + b"]" * 2000,
        ):
            with subtests.test(payload=payload[:80]):
                response = http_response("https://index.crates.io/gi/t-/git-cliff", b"HTTP/1.1 200 OK\r\n\r\n" + payload)
                with attribute(toolchain_upgrade, "open_https", returns(response)):
                    with pytest.raises(ValueError):
                        toolchain_upgrade.latest_stable("git-cliff")

    def test_registry_accepts_unicode_separators_in_future_fields(self):
        payload = '{"name":"git-cliff","vers":"3.0.0","yanked":false,"future":"before\u2028after"}\n'.encode()
        response = http_response("https://index.crates.io/gi/t-/git-cliff", f"HTTP/1.1 200 OK\r\nContent-Length: {len(payload)}\r\n\r\n".encode() + payload)
        with attribute(toolchain_upgrade, "open_https", returns(response)):
            assert toolchain_upgrade.latest_stable("git-cliff") == "3.0.0"

    def test_adoption_preserves_unicode_prose_and_removes_only_real_target_mirrors(self, subtests):
        authority = python_baseline.baseline()
        for separator in ("\x85", "\u2028", "\u2029"):
            for newline in ("\n", "\r\n"):
                with subtests.test(separator=separator, newline=newline), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory).resolve()
                    prose = f'a{separator}b{separator}c{separator}d\ntarget-version = "py313"\npython-version = "3.13"\n'
                    prefix = f'note = """{prose}"""\n'
                    source = (
                        prefix
                        + '[project]\nname="consumer"\nversion="1.0.0"\nrequires-python=">=3.13"\n'
                        + '[tool.uv]\npackage=false\nrequired-version="==0.12.19"\n'
                        + '[dependency-groups]\ntooling=["research-repo-tools==0.1.6"]\n'
                        + 'dev=[{include-group="tooling"}]\n'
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
                        attribute(python_adoption, "select_files", returns(tuple(before))),
                        attribute(python_adoption, "get_safe_executable", returns("mock-uv")),
                        attribute(toolchain.Runtime, "uv_status", returns(toolchain.Status("uv", "0.12.19", "0.12.19", "mock-uv", True))),
                        attribute(python_adoption, "run_safe_command", execute),
                    ):
                        plan = python_adoption.plan_python_adoption(config.load(root=root))
                    assert {path.name: path.read_bytes() for path in root.iterdir()} == before
                    candidate = dict(plan.replacements)["pyproject.toml"].decode()
                    assert candidate.startswith(prefix.replace("\n", newline))
                    document = tomllib.loads(candidate)
                    assert document["note"] == prose
                    assert document["tool"]["ruff"] == {"line-length": 100}
                    assert document["tool"]["ty"]["environment"] == {}
                    assert document["dependency-groups"]["tooling"] == [f"research-repo-tools=={authority.package_version}"]

    def test_adoption_interrupts_preserve_original_environment_or_report_recovery(self, subtests):
        for phase in ("backup", "restore-before", "restore-after"):
            with subtests.test(phase=phase), tempfile.TemporaryDirectory(prefix="adoption interrupt ") as directory:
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
                    attribute(python_adoption, "select_files", returns(plan.inventory)),
                    attribute(python_adoption, "get_safe_executable", returns("mock-uv")),
                    attribute(toolchain.Runtime, "sync", returns(None)),
                    attribute(toolchain.Runtime, "environment", returns({})),
                    attribute(python_adoption, "_sync", failed_sync),
                    attribute(Path, "rename", interrupted_rename),
                    pytest.raises(BaseException) as caught,
                ):
                    python_adoption.apply_python_adoption(plan)
                assert manifest.read_bytes() == b"original declarations\r\n"
                backups = list(root.glob(".venv.rrt-backup-*"))
                if phase == "restore-before":
                    assert isinstance(caught.value, BaseExceptionGroup)
                    assert caught.value.exceptions[0] is failure
                    recovery = caught.value.exceptions[1]
                    assert isinstance(recovery, files.RecoveryError)
                    assert recovery.backup is not None
                    assert recovery.__cause__ is interrupt
                    assert backups == [recovery.backup]
                    assert (recovery.backup / "pyvenv.cfg").read_bytes() == original
                    assert not environment.exists()
                else:
                    assert caught.value is (interrupt if phase == "backup" else failure)
                    assert (environment / "pyvenv.cfg").read_bytes() == original
                    assert backups == []
                assert sorted(path.name for path in root.iterdir()) == [".venv" if not backups else backups[0].name, manifest.name]

    def test_adoption_keeps_helper_permissions_and_refuses_linked_environment(self):
        with tempfile.TemporaryDirectory(prefix="adoption consumer ") as directory:
            root = Path(directory).resolve()
            authority = python_baseline.baseline()
            (root / "pyproject.toml").write_bytes(
                (
                    '[project]\nname="consumer"\nversion="1.0.0"\nrequires-python=">=3.13"\n'
                    '[tool.uv]\npackage=true\nrequired-version="==0.12.19"\n'
                    f'[dependency-groups]\ntooling=["research-repo-tools=={authority.package_version}"]\n'
                    'dev=[{include-group="tooling"}]\n'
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
                    assert (cwd / helper.name).stat().st_mode & 0o111 == helper.stat().st_mode & 0o111
                    assert (cwd / helper.name).read_bytes() == helper.read_bytes()
                    (cwd / "uv.lock").write_bytes(b"candidate lock\n")
                return subprocess.CompletedProcess([], 0, "", "")

            with (
                attribute(python_adoption, "select_files", returns(inventory)),
                attribute(python_adoption, "get_safe_executable", returns("mock-uv")),
                attribute(toolchain.Runtime, "uv_status", returns(toolchain.Status("uv", "0.12.19", "0.12.19", "mock-uv", True))),
                attribute(python_adoption, "run_safe_command", Recorder(execute)) as runner,
            ):
                plan = python_adoption.plan_python_adoption(config.load(root=root))
                other = root / "external environment"
                other.mkdir()
                (other / "pyvenv.cfg").write_bytes(b"external environment\r\n")
                environment = root / ".venv"
                link_directory(environment, other)
                assert environment.resolve() == other
                runner.calls.clear()
                with pytest.raises(ValueError, match="regular project virtual environment"):
                    python_adoption.apply_python_adoption(plan)
                assert not runner.calls
            assert before == {name: (root / name).read_bytes() for name in inventory}
            assert (other / "pyvenv.cfg").read_bytes() == b"external environment\r\n"
            assert not (root / "uv.lock").exists()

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
            with temporary_mapping(os.environ, {"RESEARCH_REPO_TOOLS_HOME": str(root / "managed")}):
                settings = config.load(root=consumer)
                runtime = toolchain.Runtime(load(settings))
                obsolete = runtime.cargo_root(runtime.plan.cargo[0]).with_name("2.13.0")
                obsolete.mkdir(parents=True)
                assert [item.path for item in plan_clean(settings).removals] == [obsolete]
                assert plan_clean(settings, keep_roots=(Path("../retained"),)).removals == ()
                assert cli.main(["--root", str(consumer), "toolchain", "clean", "--keep-root", "../retained", "--apply"]) == 0
                assert obsolete.is_dir()

    def test_private_python_alias_removal_preserves_user_store(self):
        with tempfile.TemporaryDirectory(prefix="python cleanup spaces ") as directory:
            root = Path(directory).resolve()
            (root / "pyproject.toml").write_bytes(b'[tool.uv]\nrequired-version="==0.12.19"\n')
            (root / ".python-version").write_bytes(b"3.15\r\n")
            with temporary_mapping(os.environ, {"RESEARCH_REPO_TOOLS_HOME": str(root / "managed"), "UV_TOOL_DIR": str(root / "tools")}):
                settings = config.load(root=root)
                runtime = toolchain.Runtime(load(settings))
                system = "windows" if "windows" in runtime.host else "macos" if "darwin" in runtime.host else "linux"
                arch = runtime.host.split("-", 1)[0]
                key = f"cpython-3.13.7-{system}-{arch}-none"
                old = runtime.base / "python" / key
                old.mkdir(parents=True)
                (old / "sentinel").write_bytes(b"obsolete private interpreter")
                alias = old.with_name(key.replace("3.13.7", "3.13"))
                link_directory(alias, old)
                assert alias.resolve() == old
                user = root / "user Python"
                user.mkdir()
                (user / "sentinel").write_bytes(b"user-owned")
                entry = dict(key=key, version="3.13.7", path=str(alias / "sentinel"), os=system, arch=arch, implementation="cpython", variant="default")

                def inventory(_command, args, **kwargs):
                    if args[:2] == ["python", "list"]:
                        assert kwargs["env"]["UV_PYTHON_INSTALL_DIR"] == str(runtime.base / "python")
                        output = json.dumps([entry])
                    else:
                        assert args[:2] == ["tool", "dir"]
                        output = str(root / "tools")
                    return subprocess.CompletedProcess([], 0, output, "")

                with (
                    attribute(toolchain.Runtime, "uv_status", returns(toolchain.Status("uv", "0.12.19", "0.12.19", "mock-uv", True))),
                    attribute(toolchain_clean, "run_safe_command", inventory),
                ):
                    preview = plan_clean(settings)
                    assert [entry.path for entry in preview.removals] == [alias, old]
                    apply_clean(preview, settings)
                assert not (alias.exists() or alias.is_symlink() or alias.is_junction())
                assert not old.exists()
                assert (user / "sentinel").read_bytes() == b"user-owned"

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
            with temporary_mapping(os.environ, {"RESEARCH_REPO_TOOLS_HOME": str(root / "managed")}):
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
                assert {entry.path for entry in preview.removals} == set(stale)
                assert all(path.is_dir() for path in stale)
                assert cli.main(["--root", str(root), "toolchain", "clean"]) == 0
                assert all(path.is_dir() for path in stale)
                apply_clean(preview, settings)
                assert all(not path.exists() for path in stale)
                assert all((path / "sentinel").read_bytes() == b"owned fixture\r\n" for path in retained)
                assert plan_clean(settings).removals == ()


class _SharingViolation(PermissionError):
    winerror = 32


class TestManagedReleaseConsumer:
    """The supported CLI authenticates only metadata and repairs verified caches."""

    @pytest.fixture(autouse=True)
    def prepare_managed_release_consumer(self, resources):
        directory = resources.enter_context(tempfile.TemporaryDirectory(prefix="managed release consumer "))
        self.root = Path(directory).resolve()
        (self.root / "pyproject.toml").write_bytes(
            b'[tool.uv]\nrequired-version="==0.12.19"\n[tool.research-repo-tools.toolchain.binaries]\nosv-scanner="2.6.0"\n'
        )
        (self.root / ".python-version").write_bytes(b"3.15\n")
        self.originals = {path: path.read_bytes() for path in self.root.iterdir()}
        resources.enter_context(
            temporary_mapping(
                os.environ, {"RESEARCH_REPO_TOOLS_HOME": str(self.root / "managed"), "GITHUB_TOKEN": "synthetic-github", "GH_TOKEN": "synthetic-gh"}
            )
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
            assert request.full_url == "https://api.github.com/repos/google/osv-scanner/releases/tags/v2.6.0"
            assert request.get_header("Authorization") == "Bearer synthetic-github"
            self.requests.append(request.full_url)
            if self.failure == "metadata":
                raise urllib.error.URLError("synthetic-github and synthetic-gh denied")
            return io.BytesIO(json.dumps(self.metadata).encode("utf-8"))

        class AssetResponse(io.BytesIO):
            def geturl(response):
                return self.url

        class AssetOpener:
            def open(opener, url, *, timeout):
                assert url == self.url  # Asset downloads carry no authenticated Request.
                self.downloads.append(url)
                return AssetResponse(b"damaged transfer" if self.failure == "checksum" else self.payload)

        def probe(command, args, *, cwd, env, **kwargs):
            assert args == ["--version"]
            self.probes.append(Path(command))
            if self.failure == "sharing" and len(self.probes) == 1:
                raise _SharingViolation("staged executable is in use")
            if self.failure == "probe":
                raise subprocess.CalledProcessError(19, [command, *args], stderr="synthetic-github and synthetic-gh probe failure")
            return process.run_command(sys.executable, ["-I", "-X", "utf8", str(FIXTURES / "consumer_environment.py"), "setup", command], cwd=cwd, env=env)

        resources.enter_context(attribute(prebuilt_tools, "open_https", metadata))
        resources.enter_context(substitute("urllib.request.build_opener", returns(AssetOpener())))
        resources.enter_context(attribute(prebuilt_tools, "run_safe_command", probe))
        # Binary-only sync must work even when ordinary tools are unavailable.
        for name in ("sync", "inspect", "uv_status", "python_status"):
            resources.enter_context(attribute(toolchain.Runtime, name, raises(AssertionError(f"binary sync called {name}"))))

    def invoke(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = cli.main(["--root", str(self.root), "toolchain", "sync-binaries"])
        assert {path: path.read_bytes() for path in self.originals} == self.originals
        assert not (self.root / ".venv").exists()
        assert os.environ["GITHUB_TOKEN"] == "synthetic-github"
        assert os.environ["GH_TOKEN"] == "synthetic-gh"
        assert "synthetic-github" not in stdout.getvalue() + stderr.getvalue()
        assert "synthetic-gh" not in stdout.getvalue() + stderr.getvalue()
        return status, stdout.getvalue(), stderr.getvalue()

    def test_cold_warm_and_damaged_caches_use_exact_pins_and_credential_free_children(self):
        assert self.invoke()[0] == 0
        assert self.target.read_bytes() == self.payload
        assert len(self.requests) == 1
        assert len(self.downloads) == 1
        assert len(self.probes) == 2  # Staged candidate, then published file.
        assert self.invoke()[0] == 0
        assert len(self.requests) == 1
        assert len(self.downloads) == 1
        assert self.probes[-1] == self.target
        self.target.write_bytes(b"damaged cached binary")
        assert self.invoke()[0] == 0
        assert self.target.read_bytes() == self.payload
        assert len(self.requests) == 2
        assert len(self.downloads) == 2
        assert len(self.probes) == 6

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

        with attribute(os, "replace", replace_with_contention):
            status, _, stderr = self.invoke()
        assert status == 0, stderr
        assert self.target.read_bytes() == self.payload
        assert len(publications) == 2
        assert publications[0] == publications[1]
        assert self.probes == [publications[0], publications[0], self.target]
        assert self.downloads == [self.url]

    def test_persistent_lock_and_unrelated_permission_error_preserve_cached_binary(self, subtests):
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b"previous cached binary")
        replace = os.replace
        for error in (_SharingViolation("persistent lock"), PermissionError("access denied")):
            with subtests.test(error=error):
                attempts = []

                def fail_publication(source, destination):
                    if Path(destination) == self.target:
                        attempts.append(source)
                        assert len(attempts) < 20, "unbounded publication retries"
                        raise error
                    return replace(source, destination)

                with attribute(os, "replace", fail_publication), substitute("time.sleep", returns(None)):
                    status, _, stderr = self.invoke()
                assert status == 1
                assert str(error) in stderr
                assert self.target.read_bytes() == b"previous cached binary"
                assert list(self.target.parent.iterdir()) == [self.target]
                if isinstance(error, _SharingViolation):
                    assert len(attempts) > 1
                else:
                    assert len(attempts) == 1

    def test_lookup_checksum_and_probe_failures_preserve_cache_and_redact_diagnostics(self, subtests):
        self.target.parent.mkdir(parents=True)
        for failure, expected in (("metadata", "lookup failed"), ("checksum", "does not match its recorded SHA-256 digest"), ("probe", "exit status 19")):
            with subtests.test(failure=failure):
                self.failure = failure
                self.target.write_bytes(b"previous cached binary")
                self.probes.clear()
                status, stdout, stderr = self.invoke()
                assert status == 1
                assert stdout == ""
                assert expected in stderr
                if failure in {"metadata", "probe"}:
                    assert "[REDACTED]" in stderr
                assert self.target.read_bytes() == b"previous cached binary"
                assert list(self.target.parent.iterdir()) == [self.target]
                if failure in {"metadata", "checksum"}:
                    assert self.probes == [self.target]
        self.failure = None
        assert self.invoke()[0] == 0
        assert self.target.read_bytes() == self.payload


def test_aggregate_clean_prunes_only_the_selected_uv_cache_from_uv_run(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    cache = root / "shared uv cache"
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("UV_")}
    env.update(UV_CACHE_DIR=str(cache), UV_LOCK_TIMEOUT="3", UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never", RESEARCH_REPO_TOOLS_HOME=str(root / "managed"))
    version = process.run_command("uv", ["--version"], cwd=root, env=env).stdout.split()[1]
    (root / "pyproject.toml").write_bytes(f'[tool.uv]\nrequired-version="=={version}"\n'.encode())
    (root / ".python-version").write_bytes(b"3.15\n")
    process.run_command("uv", ["run", "--no-sync", sys.executable, "--version"], cwd=root, env=env)
    assert (cache / "CACHEDIR.TAG").is_file()
    stale = cache / "archive-v0" / "unreferenced"
    stale.mkdir(parents=True)
    (stale / "sentinel").write_bytes(b"old cache entry")
    shard = root / ".coverage.worker"
    shard.write_bytes(b"unused")
    args = ["run", "--no-cache", "--no-sync", "--no-python-downloads", sys.executable, "-I", "-m", "research_repo_tools", "clean"]
    preview = process.run_command("uv", [*args, "--dry-run"], cwd=root, env=env, timeout=45)
    assert "Preview only" in preview.stdout and shard.is_file() and stale.exists()
    result = process.run_command("uv", args, cwd=root, env=env, timeout=45, check=False)
    assert result.returncode == 0, result.stderr
    assert "Removed" in result.stderr and not stale.exists() and not shard.exists()
    repeat = process.run_command("uv", args, cwd=root, env=env, timeout=45)
    assert "Removed 0 coverage entries" in repeat.stdout and not stale.exists()
