"""The standalone consumer suite honors the same Git policy as pytest fixtures."""

import shutil
import subprocess
from pathlib import Path

import pytest

pytest_plugins = ("pytester",)


@pytest.mark.parametrize("skip", [False, True], ids=["default", "skip-git"])
def test_standalone_git_fixture_selection(skip, pytester, monkeypatch):
    # Collect a fresh module so the skip marker reads this case's environment.
    suite = pytester.path / "test_policy.py"
    shutil.copyfile(Path(__file__).with_name("public_publication_consumer.py"), suite)
    if skip:
        monkeypatch.setenv("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS", "1")
    else:
        monkeypatch.delenv("RESEARCH_REPO_TOOLS_SKIP_GIT_MUTATIONS", raising=False)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected subprocess during collection or skip"))
    args = ["--disable-plugin-autoload", "-p", "no:cacheprovider", f"{suite}::TestGitPublicationConsumer"]
    if not skip:
        args.append("--collect-only")
    recorder = pytester.inline_run(*args)
    assert recorder.ret == pytest.ExitCode.OK
    items = recorder.getcalls("pytest_itemcollected")
    assert len(items) == 2
    for call in items:
        mark = call.item.get_closest_marker("skipif")
        assert mark is not None and bool(mark.args[0]) == skip
    recorder.assertoutcome(skipped=2 if skip else 0)
