"""Fixture setup rejects inherited destinations before any native mutation."""

import json
import os
import shutil
import subprocess
import sys
from collections import ChainMap
from pathlib import Path

import pytest

from tests.doubles import temporary_mapping
from tests.fixture_environment import _windows_workflow_bash, cargo_environment, copy_consumer_support, git_environment, pytest_environment, rust_channel
from tests.fixtures import directory_alias


def test_directory_alias_cleans_up_after_failure_and_can_be_reused(tmp_path):
    target, alias = tmp_path / "original", tmp_path / "simulated"
    target.mkdir()
    (target / "keep").write_bytes(b"original")
    with pytest.raises(RuntimeError, match="interrupted"):
        with directory_alias(target, alias):
            assert target.samefile(alias) and alias.samefile(target)
            (alias / "child").mkdir()
            raise RuntimeError("interrupted")
    assert not alias.exists()
    with directory_alias(target, alias):
        assert alias.samefile(target)
        assert list(alias.iterdir()) == []
    assert not alias.exists()
    with directory_alias(target, target):
        assert target.is_dir()
    assert (target / "keep").read_bytes() == b"original"


def test_workflow_child_cannot_consume_script_or_read_caller_bash_startup(tmp_path, run_workflow_step):
    startup = tmp_path / "caller startup.sh"
    startup.write_bytes(b"exit 78\n")
    result = run_workflow_step(
        "cat >/dev/null\nprintf '%s' 'completed'\n",
        cwd=tmp_path,
        env={**os.environ, "BASH_ENV": startup.as_posix()},
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == b"completed"
    assert result.stderr == b""


@pytest.mark.parametrize(("path_dir", "shell_dir"), [("bin", "bin"), ("usr/bin", "usr/bin"), ("cmd", "bin"), ("cmd", "usr/bin")])
def test_windows_workflow_bash_finds_git_after_other_shells(tmp_path, monkeypatch, path_dir, shell_dir):
    wsl = tmp_path / "Windows" / "System32"
    other = tmp_path / "other" / "bin"
    git = tmp_path / "Portable Git"
    for directory in (wsl, other, git / shell_dir, git / "cmd"):
        directory.mkdir(parents=True)
    (wsl / "bash.exe").touch()
    (other / "sh.exe").touch()
    (other / "bash.exe").touch()
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, (wsl, other, git / path_dir))))
    assert _windows_workflow_bash() is None
    (git / "cmd" / "git.exe").touch()
    bash = git / shell_dir / "bash.exe"
    bash.touch()
    assert _windows_workflow_bash() == str(bash)


def run_fixture_cases(cwd, poisoned, *nodes):
    """Run the selected tests in a fresh interpreter and verify that they restore the injected variables."""
    script = """import json, os, sys
import pytest
expected = json.loads(sys.argv[1])
status = pytest.main(["--disable-plugin-autoload", "-p", "no:cacheprovider", "-q", *sys.argv[2:]])
assert {key: os.environ.get(key) for key in expected} == expected
raise SystemExit(status)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", "-c", script, json.dumps(poisoned), *nodes],
        cwd=cwd,
        env=ChainMap(poisoned, pytest_environment()),
        capture_output=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"{len(nodes)} passed".encode() in result.stdout


@pytest.mark.parametrize(
    "suite,class_name,method",
    [
        ("cargo_docs/public_cargo_docs_consumer.py", "TestCargoDocumentation", "test_consumer_config_and_explicit_cfg_reach_packaged_rustdoc"),
        ("cargo_examples/public_cargo_examples_consumer.py", "TestNativeCargo", "test_native_discovery_feature_builds_and_actual_artifact_paths"),
    ],
)
def test_native_cargo_fixtures_ignore_conflicting_ambient_settings(tmp_path: Path, suite: str, class_name: str, method: str):
    home = tmp_path / "ambient-cargo"
    home.mkdir()
    config = b'[build]\nrustc = "nonexistent-ambient-rustc"\n'
    (home / "config.toml").write_bytes(config)
    poisoned = {
        "CARGO_HOME": str(home),
        "CARGO_BUILD_TARGET": "nonexistent-ambient-target",
        "CARGO_ENCODED_RUSTDOCFLAGS": "--cfg\x1fdocsrs",
        "RUSTDOCFLAGS": "--cfg docsrs",
        "RUSTFLAGS": "--invalid-ambient-flag",
        "RUSTC_WRAPPER": "nonexistent-ambient-wrapper",
        "RUSTC_BOOTSTRAP": "1",
        "RUSTUP_TOOLCHAIN": "nonexistent-ambient-toolchain",
    }
    with temporary_mapping(os.environ, poisoned):
        assert cargo_environment(tmp_path / "fixture-cargo")["RUSTUP_TOOLCHAIN"] == rust_channel()
    path = Path(__file__).resolve().parents[1] / suite
    run_fixture_cases(tmp_path, poisoned, f"{path}::{class_name}::{method}")
    assert (home / "config.toml").read_bytes() == config


def test_read_only_git_fixtures_ignore_redirected_environment(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k unrelated_outer_selection")
    tests = Path(__file__).resolve().parents[1]
    poisoned = {
        "GIT_DIR": str(tmp_path / "missing.git"),
        "GIT_WORK_TREE": str(tmp_path),
        "GIT_INDEX_FILE": str(tmp_path / "missing-index"),
        "GIT_DEFAULT_HASH": "sha256",
        "GIT_CONFIG_PARAMETERS": "invalid ambient configuration",
    }
    run_fixture_cases(
        tmp_path,
        poisoned,
        f"{tests / 'utilities/test_justfile_format.py'}::test_justfile_policy_keeps_crlf_out_of_formatter_input[justfile]",
        f"{tests / 'utilities/public_api_consumer.py'}::TestProcess::test_git_bytes_and_clean_filters",
    )


def test_git_environment_removes_selectors_and_preserves_mutation_control():
    original = {
        "PATH": "fixture executables",
        "GIT_DIR": "external/.git",
        "GIT_WORK_TREE": "external",
        "GIT_INDEX_FILE": "external/index",
        "GIT_COMMON_DIR": "external/common",
        "GIT_CONFIG_PARAMETERS": "user hooks",
        "git_config_global": "external/config",
        "RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS": "1",
    }
    isolated = git_environment(original)
    assert isolated == {
        "PATH": "fixture executables",
        "RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TEMPLATE_DIR": "",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": os.devnull,
        "GIT_CONFIG_KEY_1": "core.attributesFile",
        "GIT_CONFIG_VALUE_1": os.devnull,
    }
    assert original["GIT_DIR"] == "external/.git"


@pytest.mark.parametrize("copied", [False, True], ids=["source", "installed-layout"])
def test_isolated_consumer_sanitizes_before_first_git_call(tmp_path: Path, copied: bool):
    tests = Path(__file__).resolve().parents[1]
    suite = tests / "validation/public_validation_consumer.py"
    if copied:
        copy_consumer_support(tmp_path / "tests")
        copied_suite = tmp_path / "tests/validation" / suite.name
        copied_suite.parent.mkdir()
        shutil.copyfile(suite, copied_suite)
        suite = copied_suite
    child = """import os, runpy, sys
from pathlib import Path
import pytest
suite = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(suite.parents[2]))
from tests import fixture_environment
assert Path(fixture_environment.__file__).resolve() == suite.parents[1] / 'fixture_environment.py'
case = runpy.run_path(str(suite))['TestGitDiscovery']()
class Intercepted(Exception):
    pass
def intercept(command, **kwargs):
    assert Path(command[0]).is_absolute() and Path(command[0]).stem.casefold() == 'git'
    assert command[-2:] == ['init', '--quiet']
    assert kwargs['env'] == fixture_environment.git_environment()
    assert Path(kwargs['cwd']).is_dir()
    assert not {'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR'} & os.environ.keys()
    assert os.environ['GIT_CONFIG_GLOBAL'] == os.devnull
    assert os.environ['GIT_TEMPLATE_DIR'] == ''
    assert os.environ['GIT_CONFIG_KEY_0'] == 'core.hooksPath'
    assert os.environ['GIT_CONFIG_VALUE_0'] == os.devnull
    assert os.environ['RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS'] == '1'
    raise Intercepted
with pytest.MonkeyPatch.context() as scope:
    for name in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR'):
        scope.setenv(name, 'external')
    before = dict(os.environ)
    from contextlib import ExitStack
    scope.setattr('subprocess.run', intercept)
    with ExitStack() as resources:
            try:
                case.test_tracked_and_new_nonignored_python_files_are_selected(resources)
            except Intercepted:
                pass
            else:
                raise AssertionError('fixture did not reach the intercepted Git boundary')
    assert dict(os.environ) == before
print('isolated fixture transport checked')
"""
    environment = {**os.environ, "RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS": "1"}
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", "-c", child, str(suite)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "isolated fixture transport checked\n"
    assert result.stderr == ""
