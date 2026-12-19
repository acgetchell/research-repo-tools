"""The installed public workflow suite also runs against the checkout."""

import os
from subprocess import CompletedProcess

from research_repo_tools import process
from tests.doubles import Recorder, attribute, returns
from tests.fixtures import fixture_git


def test_git_fixture_isolates_repository_configuration_and_hooks(tmp_path, monkeypatch):
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_COUNT"):
        monkeypatch.setenv(key, "ambient repository selector")
    with attribute(process, "run_git_bytes", Recorder(returns(CompletedProcess([], 0, b"")))) as git:
        fixture_git(tmp_path, "init", "--template=")
    args, kwargs = git.calls[-1]
    assert args[0][-2:] == ["init", "--template="]
    assert kwargs["env"]["GIT_CONFIG_KEY_0"] == "core.hooksPath"
    assert kwargs["env"]["GIT_CONFIG_VALUE_0"] == os.devnull
    assert "commit.gpgsign=false" in args[0]
    assert kwargs["env"]["GIT_CONFIG_GLOBAL"] == os.devnull
    assert kwargs["env"]["GIT_CONFIG_NOSYSTEM"] == "1"
    assert kwargs["env"]["GIT_CONFIG_COUNT"] == "2"
    assert not {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"}.intersection(kwargs["env"])
