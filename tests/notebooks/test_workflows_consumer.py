"""The installed public workflow suite also runs against the checkout."""

import os

from tests.doubles import Recorder, attribute
from tests.fixtures import notebooks


def test_git_fixture_isolates_repository_configuration_and_hooks(tmp_path, monkeypatch):
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_COUNT"):
        monkeypatch.setenv(key, "ambient repository selector")
    with attribute(notebooks, "run_git_bytes", Recorder()) as git:
        notebooks.fixture_git(tmp_path, "init", "--template=")
    args, kwargs = git.calls[-1]
    assert args[0][-2:] == ["init", "--template="]
    assert "core.hooksPath=" + str(tmp_path / "disabled-hooks") in args[0]
    assert "commit.gpgsign=false" in args[0]
    assert kwargs["env"]["GIT_CONFIG_GLOBAL"] == os.devnull
    assert kwargs["env"]["GIT_CONFIG_NOSYSTEM"] == "1"
    assert not {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_COUNT"}.intersection(kwargs["env"])
