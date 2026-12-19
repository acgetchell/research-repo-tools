"""Exercise the manual recovery recipe with local Git refs and a simulated GitHub/PyPI."""

import importlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_repo_tools.just_inspect import dry_run
from tests.fixtures import commit_fixture_tree, configure_fixture_git, fixture_git_text

ROOT = Path(__file__).resolve().parents[2]
TAG = "v0.3.2"
REF = f"refs/tags/{TAG}"


@pytest.fixture
def candidate(tmp_path, monkeypatch, git_mutations_allowed):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    recovery = importlib.import_module("release_recovery")
    root = tmp_path / "release café"
    bare = tmp_path / "origin.git"
    root.mkdir()
    fixture_git_text(tmp_path, "init", "--bare", str(bare))
    fixture_git_text(root, "init", "--initial-branch=main")
    configure_fixture_git(root)
    fixture_git_text(root, "remote", "add", "origin", str(bare))
    (root / "pyproject.toml").write_bytes(
        b'[project]\nname="research-repo-tools"\nversion="0.3.2"\n'
        b'[tool.research-repo-tools.release]\ndate-policy="declared"\n'
        b'[tool.research-repo-tools.changelog]\nowner="acgetchell"\nrepository="research-repo-tools"\ndate-source="citation"\n'
    )
    (root / "CITATION.cff").write_bytes(b"version: 0.3.2\ndate-released: 2026-11-23\n")
    (root / "CHANGELOG.md").write_bytes(b"# Changelog\n\n## [0.3.2] - 2026-11-23\n\n- Original feature.\n")
    (root / "justfile").write_bytes(b'set positional-arguments\nchangelog-release tag:\n    research-repo-tools changelog generate --tag "$1"\n')
    commit_fixture_tree(root, "feat: original feature")
    fixture_git_text(root, "tag", "-a", TAG, "-m", "Original candidate")
    fixture_git_text(root, "push", "origin", REF)
    old = fixture_git_text(bare, "rev-parse", REF)
    state = {"frozen": True, "published": False, "draft": True}
    record = {
        "id": 73,
        "url": f"https://api.github.com/repos/{recovery.REPOSITORY}/releases/73",
        "tag_name": TAG,
        "name": TAG,
        "draft": True,
        "prerelease": False,
        "immutable": False,
        "published_at": None,
        "assets": [],
    }

    def api(endpoint):
        if endpoint == "actions/workflows/publish.yml":
            return {"state": "disabled_manually" if state["frozen"] else "active"}
        assert endpoint == f"git/ref/tags/{TAG}"
        return {"ref": REF, "object": {"type": "tag", "sha": fixture_git_text(bare, "rev-parse", REF)}}

    monkeypatch.setattr(recovery, "api", api)
    monkeypatch.setattr(recovery, "lookup_version", lambda *args: SimpleNamespace(present=state["published"]))
    monkeypatch.setattr(recovery.release_assets, "_release_matches", lambda *args: [record] if state["draft"] else [])
    monkeypatch.setattr(recovery, "_reviewed_head", lambda directory, tag, head: None)
    monkeypatch.setenv("PATH", os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]]))
    return recovery, root, bare, old, state


def test_recovery_tag_retry_and_leased_push(candidate, monkeypatch):
    recovery, root, bare, old, state = candidate
    state["frozen"] = False
    with pytest.raises(ValueError, match="freeze publication"):
        recovery.recover(root, "record", TAG)
    state.update(frozen=True, published=True)
    with pytest.raises(ValueError, match="published on PyPI"):
        recovery.recover(root, "record", TAG)
    state["published"] = False
    assert "draft 73" in recovery.recover(root, "record", TAG)
    assert "draft 73" in recovery.recover(root, "record", TAG)
    with pytest.raises(ValueError, match="superseded commit"):
        recovery.recover(root, "tag", TAG)
    fixture_git_text(root, "commit", "--allow-empty", "-m", "fix: corrective release")
    head = fixture_git_text(root, "rev-parse", "HEAD")
    assert head in recovery.recover(root, "tag", TAG)
    new = fixture_git_text(root, "rev-parse", REF)
    assert new != old and fixture_git_text(bare, "rev-parse", REF) == old
    assert fixture_git_text(root, "cat-file", "-t", new) == "tag" and fixture_git_text(root, "rev-parse", f"{REF}^{{commit}}") == head
    assert new in recovery.recover(root, "tag", TAG)
    with pytest.raises(ValueError, match="old draft still exists"):
        recovery.recover(root, "push", TAG)
    state["draft"] = False
    with pytest.raises(ValueError, match="single push URL"):
        recovery.recover(root, "push", TAG)

    def race_before_push(directory):
        fixture_git_text(bare, "update-ref", REF, fixture_git_text(bare, "rev-parse", f"{REF}^{{commit}}"), old)
        return bare.as_uri()

    monkeypatch.setattr(recovery, "_push_destination", race_before_push)
    with pytest.raises(subprocess.CalledProcessError):
        recovery.recover(root, "push", TAG)
    assert fixture_git_text(bare, "rev-parse", REF) not in {old, new}
    with pytest.raises(ValueError, match="remote tag changed"):
        recovery.recover(root, "push", TAG)
    fixture_git_text(bare, "update-ref", REF, old, fixture_git_text(bare, "rev-parse", REF))
    monkeypatch.setattr(recovery, "_push_destination", lambda directory: bare.as_uri())
    assert "Pushed" in recovery.recover(root, "push", TAG)
    assert fixture_git_text(bare, "rev-parse", REF) == new
    assert "already points" in recovery.recover(root, "push", TAG)
    path = root.parent / "release-handoffs" / "research-repo-tools" / TAG / old / "original.json"
    assert json.loads(path.read_bytes())["draft"]["id"] == 73


def test_adopting_existing_local_tag_requires_its_saved_evidence(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    recovery = importlib.import_module("release_recovery")
    settings = recovery.config.load(root=ROOT)
    head, old, new = "a" * 40, "b" * 40, "c" * 40
    handoff = tmp_path / "handoff"
    recovery._save(handoff / old / "original.json", {"tag": TAG, "repository": recovery.REPOSITORY, "object": old, "commit": "d" * 40, "draft": None})
    monkeypatch.setattr(recovery, "_handoff_directory", lambda *_: handoff)
    monkeypatch.setattr(recovery, "_require_freeze", lambda *_: None)
    monkeypatch.setattr(recovery, "_remote_tag", lambda _: old)
    monkeypatch.setattr(recovery, "_reviewed_head", lambda *_: None)
    monkeypatch.setattr(recovery, "_draft", lambda *_: None)
    monkeypatch.setattr(recovery.config, "load", lambda **_: settings)
    monkeypatch.setattr(recovery.release_assets, "require_release_checkout", lambda *_: None)
    observations = {
        ("rev-parse", f"{old}^{{commit}}"): "d" * 40,
        ("rev-parse", "HEAD"): head,
        ("rev-parse", REF): new,
        ("cat-file", "-t", new): "tag",
        ("rev-parse", f"{new}^{{commit}}"): head,
        ("for-each-ref", "--format=%(contents)", REF): "Reviewed notes",
        ("for-each-ref", "--format=%(contents:signature)", REF): "",
    }
    monkeypatch.setattr(recovery, "_git", lambda _, *args: observations[args])

    def preview(configuration, tag, *, commit, force, dry_run):
        assert (configuration, tag, commit, force, dry_run) == (settings, TAG, head, True, True)
        return head, "Reviewed notes"

    accepted = False

    def require_evidence(configuration, tag, commit):
        assert (configuration, tag, commit) == (settings, TAG, head)
        if not accepted:
            raise ValueError("saved evidence unavailable")
        return commit

    monkeypatch.setattr(recovery.changelog, "tag_with_preflight", preview)
    monkeypatch.setattr(recovery, "require_tag_evidence", require_evidence)
    plan = handoff / head / "replacement.json"
    with pytest.raises(ValueError, match="saved evidence unavailable"):
        recovery.recover(tmp_path, "tag", TAG)
    assert not plan.exists()
    accepted = True
    assert new in recovery.recover(tmp_path, "tag", TAG)
    assert json.loads(plan.read_bytes()) == {"tag": TAG, "repository": recovery.REPOSITORY, "old": old, "new": new, "commit": head}


@pytest.mark.parametrize("damage", ["duplicate", "wrong commit", "missing draft id"])
def test_invalid_original_record_leaves_tag_and_plan_untouched(candidate, damage):
    recovery, root, bare, old, state = candidate
    recovery.recover(root, "record", TAG)
    directory = recovery._handoff_directory(root, TAG)
    record_path = directory / old / "original.json"
    record = json.loads(record_path.read_bytes())
    if damage == "duplicate":
        data = b'{"commit":"ignored",' + record_path.read_bytes()[1:]
    else:
        if damage == "wrong commit":
            record["commit"] = "e" * 40
        else:
            del record["draft"]["id"]
        data = json.dumps(record).encode()
    record_path.write_bytes(data)
    state["draft"] = False
    fixture_git_text(root, "commit", "--allow-empty", "-m", "fix: corrective release")
    with pytest.raises(ValueError, match="duplicate|original recovery record"):
        recovery.recover(root, "tag", TAG)
    assert fixture_git_text(root, "rev-parse", REF) == fixture_git_text(bare, "rev-parse", REF) == old
    assert not (directory / fixture_git_text(root, "rev-parse", "HEAD") / "replacement.json").exists()


def test_unknown_recovery_step_stops_before_accessing_release(candidate, monkeypatch):
    recovery, root, *_ = candidate
    monkeypatch.setattr(recovery, "api", lambda *_: pytest.fail("contacted GitHub for unknown step"))
    with pytest.raises(ValueError, match="unknown recovery"):
        recovery.recover(root, "unexpected", TAG)


def test_invalid_workflow_response_cannot_confirm_freeze(candidate, monkeypatch):
    recovery, root, bare, old, _ = candidate
    monkeypatch.setattr(recovery, "api", lambda *_: [])
    with pytest.raises(ValueError, match="freeze publication"):
        recovery.recover(root, "record", TAG)
    assert fixture_git_text(root, "rev-parse", REF) == fixture_git_text(bare, "rev-parse", REF) == old


@pytest.mark.skipif(shutil.which("git-cliff") is None, reason="requires the native changelog generator")
def test_recovery_notes_include_original_and_committed_corrections(candidate):
    recovery, root, bare, old, _ = candidate
    assert 'scripts/release_recovery.py "$1" "$2"' in dry_run(ROOT, "release-recover", ["notes", TAG]).stderr
    (root / "fix.txt").write_bytes(b"corrected")
    before = (root / "CHANGELOG.md").read_bytes()
    with pytest.raises(ValueError, match="review and commit the release corrections"):
        recovery.recover(root, "notes", TAG)
    assert (root / "CHANGELOG.md").read_bytes() == before
    fixture_git_text(root, "add", "fix.txt")
    fixture_git_text(root, "commit", "-m", "fix: include committed correction")
    recovery.recover(root, "notes", TAG)
    notes = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    assert notes.count("## [0.3.2]") == 1 and "2026-11-23" in notes
    assert "original feature" in notes.lower() and "include committed correction" in notes.lower()
    assert fixture_git_text(root, "rev-parse", REF) == fixture_git_text(bare, "rev-parse", REF) == old
