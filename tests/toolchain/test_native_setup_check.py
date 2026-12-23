"""Verify the native install harness cannot run against an ordinary user account."""

import io
import json
import os
import stat
import subprocess
import sys
import tomllib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from tests.fixtures import FIXTURES, load_script

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def harness():
    return load_script(ROOT / "scripts/check_setup.py")


@pytest.mark.parametrize("damage", ["empty", "duplicate", "failed", "wrong type", "missing path"])
def test_installed_tool_inventory_requires_distinct_successful_checks(harness, tmp_path, damage):
    tool = {"name": "rustc", "ok": True, "path": str(tmp_path / "rustc")}
    assert harness._installed_paths([tool]) == {"rustc": tmp_path / "rustc"}
    statuses = {
        "empty": [],
        "duplicate": [tool, tool],
        "failed": [{**tool, "ok": False}],
        "wrong type": [{**tool, "ok": "false"}],
        "missing path": [{**tool, "path": ""}],
    }
    with pytest.raises(ValueError, match="toolchain check"):
        harness._installed_paths(statuses[damage])


@pytest.mark.parametrize("rule_ids", [[], ["other-rule"]])
def test_native_check_requires_the_synthetic_sarif_result(harness, tmp_path, monkeypatch, rule_ids):
    def run(command, *, cwd, env, expected):
        assert command[4] == "gitleaks" and expected == 1
        if command[command.index("--report-format") + 1] == "json":
            report = [
                {
                    "RuleID": "fixture",
                    "Secret": "REDACTED",
                    "File": "synthetic secret.txt",
                    "Commit": "",
                    "StartLine": 1,
                    "EndLine": 1,
                    "StartColumn": 8,
                    "EndColumn": 37,
                }
            ]
        else:
            report = {"version": "2.1.0", "runs": [{"tool": {}, "results": [{"ruleId": rule, "message": {}} for rule in rule_ids]}]}
        Path(command[command.index("--report-path") + 1]).write_bytes(json.dumps(report).encode())
        return ""

    monkeypatch.setattr(harness, "run", run)
    with pytest.raises(AssertionError, match="Gitleaks sarif did not report exactly the synthetic finding"):
        harness.check_security_binaries(tmp_path, "cli", {})


def generator_pin(harness, command, cwd, env):
    expected = [str(harness.binary(Path(sys.executable).parent, "just")), "--justfile", str(ROOT / "justfile"), "--evaluate", "git_cliff_version"]
    if command != expected:
        return None
    assert cwd == ROOT
    assert "GITHUB_TOKEN" not in env and "GH_TOKEN" not in env
    return "2.14.2\n"


def test_timeout_preserves_both_streams_and_redacts_credentials(harness, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GH_TOKEN", "fixture-secret")
    failure = subprocess.TimeoutExpired(["fixture-tool"], 3600, output=b"install progress\r\n", stderr=b"blocked fixture-secret\xff")

    def timeout(*args, **kwargs):
        raise failure

    monkeypatch.setattr(harness.subprocess, "run", timeout)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        harness.run(["fixture-tool"], cwd=tmp_path, env={})
    assert caught.value is failure
    output = capsys.readouterr()
    assert "install progress" in output.err
    assert "blocked [REDACTED]\ufffd" in output.err
    assert "fixture-secret" not in output.out + output.err


def test_native_probe_preserves_unicode_results_with_an_ascii_console(harness, tmp_path):
    """Both command and result can contain characters outside the runner console's encoding."""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    command = [sys.executable, str(FIXTURES / "process_command.py"), "streams", "résultat", "分析", "0"]
    log = io.BytesIO()
    with io.TextIOWrapper(log, encoding="ascii", newline="\n") as stream, redirect_stdout(stream), redirect_stderr(stream):
        assert harness.run(command, cwd=tmp_path, env=env) == "résultat\n"
        assert log.getvalue().endswith(b"r\\xe9sultat\n\\u5206\\u6790\n")


@pytest.mark.parametrize("status", [0, 7])
def test_completed_native_probe_redacts_both_streams_and_preserves_result(harness, tmp_path, monkeypatch, capsys, status):
    """The parser receives the original probe output while CI logs mask both credentials."""
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-parent-token")
    output = "parsed fixture-child-token\n"
    monkeypatch.setattr(harness.subprocess, "run", lambda args, **kwargs: subprocess.CompletedProcess(args, status, output, "fixture-parent-token\n"))
    command = ["fixture-tool", "fixture-child-token"]
    env = {"GH_TOKEN": "fixture-child-token"}
    if status:
        with pytest.raises(RuntimeError, match="Expected exit 0, got 7") as caught:
            harness.run(command, cwd=tmp_path, env=env)
        assert "fixture-child-token" not in str(caught.value)
    else:
        assert harness.run(command, cwd=tmp_path, env=env) == output
    captured = capsys.readouterr()
    assert "fixture-child-token" not in captured.out and "parsed [REDACTED]\n" in captured.out
    assert captured.err == "[REDACTED]\n"


@pytest.mark.parametrize("actions,runner", [(None, None), ("true", None), ("true", "self-hosted"), ("false", "github-hosted")])
def test_native_check_refuses_local_and_self_hosted_execution(harness, tmp_path, monkeypatch, actions, runner):
    for name, value in (("GITHUB_ACTIONS", actions), ("RUNNER_ENVIRONMENT", runner)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    def unexpected(*args, **kwargs):
        pytest.fail("native check attempted an operation before rejecting a non-disposable runner")

    monkeypatch.setattr(harness.subprocess, "run", unexpected)
    monkeypatch.setattr(harness, "native_workspace", unexpected)
    with pytest.raises(RuntimeError, match="disposable GitHub-hosted runner"):
        harness.check(tmp_path / "nonexistent distributions")


def test_native_workspace_uses_runner_temp_instead_of_nested_user_temp(harness, tmp_path, monkeypatch):
    runner_temp = tmp_path / "runner temp"
    runner_temp.mkdir()
    user_temp = tmp_path / "Users" / "runneradmin" / "AppData" / "Local" / "Temp"
    user_temp.mkdir(parents=True)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    monkeypatch.setenv("TMPDIR", str(user_temp))
    monkeypatch.setenv("TEMP", str(user_temp))
    monkeypatch.setenv("TMP", str(user_temp))
    monkeypatch.setattr(harness.shutil, "which", lambda _name: "uv")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    (tmp_path / f"research_repo_tools-{version}-py3-none-any.whl").touch()
    workspaces = []

    class StopBeforeInstalling(Exception):
        pass

    def stop(command, *, cwd, env, **kwargs):
        if (pin := generator_pin(harness, command, cwd, env)) is not None:
            return pin
        assert command == ["uv", "lock", "--managed-python"]
        assert cwd.name == "consumer with spaces"
        assert cwd.parent.parent == runner_temp.resolve()
        assert Path(env["RESEARCH_REPO_TOOLS_HOME"]).is_relative_to(cwd.parent)
        manifest = tomllib.loads((cwd / "pyproject.toml").read_text(encoding="utf-8"))
        assert manifest["tool"]["research-repo-tools"]["toolchain"]["cargo"]["cargo-edit"] == "0.13.13"
        assert manifest["tool"]["research-repo-tools"]["toolchain"]["cargo"]["git-cliff"] == "2.14.2"
        workspaces.append(cwd.parent)
        raise StopBeforeInstalling

    monkeypatch.setattr(harness, "run", stop)
    with pytest.raises(StopBeforeInstalling):
        harness.check(tmp_path)
    assert len(workspaces) == 1 and not workspaces[0].exists()
    assert not list(user_temp.iterdir())


def test_native_workspace_recreates_empty_installation_homes_at_stable_paths(harness, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    paths = []
    for _ in range(2):
        with harness.native_workspace() as workspace:
            paths.append(workspace)
            assert list(workspace.iterdir()) == []
            tools = Path(harness.isolated_environment(workspace)["RESEARCH_REPO_TOOLS_HOME"])
            tools.mkdir()
            binary = tools / "readonly-tool.exe"
            binary.write_bytes(b"disposable installed tool")
            binary.chmod(stat.S_IRUSR)
        assert not workspace.exists()
    assert paths[0] == paths[1]


@pytest.mark.parametrize("kind", ["directory", "file"])
def test_native_workspace_preserves_preexisting_state(harness, tmp_path, monkeypatch, kind):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    workspace = tmp_path / "rrt-setup"
    if kind == "directory":
        workspace.mkdir()
        sentinel = workspace / "sentinel"
    else:
        sentinel = workspace
    sentinel.write_bytes(b"existing state must survive")
    with pytest.raises(FileExistsError), harness.native_workspace():
        pytest.fail("preexisting workspace was reused")
    assert sentinel.read_bytes() == b"existing state must survive"


def test_native_environment_replaces_inherited_installation_and_project_overrides(harness, tmp_path, monkeypatch):
    overrides = (
        "UV_PROJECT",
        "UV_PROJECT_ENVIRONMENT",
        "UV_WORKING_DIR",
        "UV_ENV_FILE",
        "UV_TOOL_BIN_DIR",
        "UV_TOOL_DIR",
        "UV_PYTHON_INSTALL_DIR",
        "UV_CACHE_DIR",
        "RUSTUP_HOME",
        "CARGO_HOME",
        "RESEARCH_REPO_TOOLS_HOME",
        "PYTHONPATH",
        "PYTHONHOME",
        "VIRTUAL_ENV",
        "ZDOTDIR",
        "BASH_ENV",
        "ENV",
    )
    for name in overrides:
        monkeypatch.setenv(name, "outside-fixture")
    compiler_bin = tmp_path / "native-compiler"
    monkeypatch.setenv("PATH", os.pathsep.join([str(Path(sys.executable).parent), str(compiler_bin), str(ROOT / ".venv" / "Scripts")]))
    monkeypatch.setenv("SDKROOT", "native-sdk")
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-github-token")
    monkeypatch.setenv("GH_TOKEN", "fixture-gh-token")
    original = dict(os.environ)
    env = harness.isolated_environment(tmp_path)
    assert dict(os.environ) == original
    assert env["PATH"] == str(compiler_bin)
    assert env["SDKROOT"] == "native-sdk"
    assert "GITHUB_TOKEN" not in env and "GH_TOKEN" not in env
    authenticated = harness.release_environment(env)
    assert authenticated["GITHUB_TOKEN"] == "fixture-github-token"
    assert authenticated["GH_TOKEN"] == "fixture-gh-token"
    assert {key: value for key, value in authenticated.items() if key not in {"GITHUB_TOKEN", "GH_TOKEN"}} == env
    assert dict(os.environ) == original
    assert all(value != "outside-fixture" for name, value in env.items() if name in overrides)
    for name in ("UV_TOOL_BIN_DIR", "UV_TOOL_DIR", "UV_PYTHON_INSTALL_DIR", "UV_CACHE_DIR", "RESEARCH_REPO_TOOLS_HOME"):
        assert Path(env[name]).is_relative_to(tmp_path)


def test_native_environment_retains_only_the_explicit_compilation_cache(harness, tmp_path, monkeypatch):
    cache = tmp_path / "build cache"
    cache.mkdir()
    (cache / "retained-object").write_bytes(b"compiled fixture")
    monkeypatch.setenv("RESEARCH_REPO_TOOLS_CARGO_BUILD_HOME", str(cache))
    monkeypatch.setenv("CARGO_TARGET_DIR", str(tmp_path / "unrelated project target"))
    first = harness.isolated_environment(tmp_path / "first")
    second = harness.isolated_environment(tmp_path / "second")
    assert first["RESEARCH_REPO_TOOLS_CARGO_BUILD_HOME"] == second["RESEARCH_REPO_TOOLS_CARGO_BUILD_HOME"] == str(cache)
    assert first["RESEARCH_REPO_TOOLS_HOME"] != second["RESEARCH_REPO_TOOLS_HOME"]
    assert not Path(first["RESEARCH_REPO_TOOLS_HOME"]).exists() and not Path(second["RESEARCH_REPO_TOOLS_HOME"]).exists()
    assert "CARGO_TARGET_DIR" not in first and "CARGO_TARGET_DIR" not in second
    assert (cache / "retained-object").read_bytes() == b"compiled fixture"


def test_native_release_operation_follows_credential_free_locked_package_installation(harness, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-github")
    monkeypatch.setenv("GH_TOKEN", "synthetic-gh")
    monkeypatch.setattr(harness.shutil, "which", lambda _name: "uv")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    (tmp_path / f"research_repo_tools-{version}-py3-none-any.whl").touch()
    calls = []

    class StopBeforeNativeDownload(Exception):
        pass

    def run(command, *, cwd, env, **kwargs):
        calls.append(command)
        if (pin := generator_pin(harness, command, cwd, env)) is not None:
            return pin
        if command[0] == "uv":
            assert "GITHUB_TOKEN" not in env and "GH_TOKEN" not in env
            if command[1] == "lock":
                (cwd / "uv.lock").write_bytes(b"locked fixture\n")
                return ""
            assert command[-3:] == ["toolchain", "check", "--json"]
            return '[{"name":"rustup","ok":false}]'
        scripts = cwd / ".venv" / ("Scripts" if os.name == "nt" else "bin")
        assert command == [str(harness.binary(scripts, "python")), "-I", "-X", "utf8", "-m", "research_repo_tools", "toolchain", "sync-binaries"]
        assert env["GITHUB_TOKEN"] == "synthetic-github" and env["GH_TOKEN"] == "synthetic-gh"
        assert (cwd / "uv.lock").read_bytes() == b"locked fixture\n"
        raise StopBeforeNativeDownload

    monkeypatch.setattr(harness, "run", run)
    with pytest.raises(StopBeforeNativeDownload):
        harness.check(tmp_path)
    assert len(calls) == 4


def test_native_shell_check_rejects_system_just_even_when_version_matches(harness, tmp_path, monkeypatch):
    env = {"UV_TOOL_BIN_DIR": str(tmp_path / "user-bin"), "PATH": "", "SHELL": "/bin/bash"}
    monkeypatch.setattr(harness, "run", lambda *args, **kwargs: "/system/just\njust 1.58.0\n")
    with pytest.raises(AssertionError):
        harness.verify_shell(tmp_path, env, "1.58.0")


@pytest.mark.parametrize(
    "requirement,locked_version,package_version,error",
    [
        ("0.4.8", "1.0.18", "0.1.0", "Cargo requirement did not advance"),
        ("1.0.18", "0.4.8", "0.1.0", "Cargo lock resolution did not advance"),
        ("1.0.18", "1.0.18", "0.2.0", "dependency update changed unrelated Cargo declarations"),
        ("1.0.18", "1.0.18", "0.1.0", None),
    ],
)
def test_native_cargo_update_rejects_incomplete_or_unrelated_changes(harness, tmp_path, monkeypatch, requirement, locked_version, package_version, error):
    builds = []

    def run(command, *, cwd, env):
        assert cwd == tmp_path
        if command[-1] == "generate-lockfile":
            (cwd / "Cargo.lock").write_text('[[package]]\nname="itoa"\nversion="0.4.8"\n', encoding="utf-8", newline="\n")
        elif command == ["just", "update-cargo-dependencies"]:
            manifest = cwd / "Cargo.toml"
            manifest.write_text(
                manifest.read_text(encoding="utf-8")
                .replace('itoa="0.4.8"', f'itoa="{requirement}"')
                .replace('version="0.1.0"', f'version="{package_version}"'),
                encoding="utf-8",
                newline="\n",
            )
            (cwd / "Cargo.lock").write_text(f'[[package]]\nname="itoa"\nversion="{locked_version}"\n', encoding="utf-8", newline="\n")
        else:
            assert command == ["research-repo-tools", "toolchain", "run", "--", "cargo", "check", "--locked", "--message-format=json"]
            builds.append(command)
            return "cargo diagnostics"
        return ""

    monkeypatch.setattr(harness, "run", run)
    if error:
        with pytest.raises(AssertionError, match=error):
            harness.check_cargo_update(tmp_path, "research-repo-tools", "just", {})
        assert not builds
    else:
        assert harness.check_cargo_update(tmp_path, "research-repo-tools", "just", {}) == "cargo diagnostics"
        assert len(builds) == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell selection; Windows setup updates the user PATH registry")
@pytest.mark.parametrize("platform,expected_shell", [("linux", "/bin/bash"), ("darwin", "/bin/zsh")])
def test_native_environment_removes_markers_that_override_the_selected_shell(harness, tmp_path, monkeypatch, platform, expected_shell):
    markers = ("NU_VERSION", "FISH_VERSION", "BASH_VERSION", "ZSH_VERSION", "KSH_VERSION", "PSModulePath")
    for name in markers:
        monkeypatch.setenv(name, "inherited-shell")
    monkeypatch.setattr(harness.sys, "platform", platform)
    env = harness.isolated_environment(tmp_path)
    assert env["SHELL"] == expected_shell
    assert not set(markers).intersection(env)
