"""Byte-level publication evidence independent of any consumer implementation."""

import os
import stat
from pathlib import Path

import pytest

from research_repo_tools import files
from tests.doubles import deny_stat_once


@pytest.mark.parametrize("external", [False, True])
def test_backup_lookup_failure_stops_mutation(tmp_path, monkeypatch, external):
    target = tmp_path.resolve() / "first"
    target.write_bytes(b"old")
    prepare = files._validate_targets if external else files._stage_bytes

    def deny_after_preparation(*args, **kwargs):
        result = prepare(*args, **kwargs)
        deny_stat_once(monkeypatch, target)
        return result

    monkeypatch.setattr(files, "_validate_targets" if external else "_stage_bytes", deny_after_preparation)
    if external:
        with pytest.raises(PermissionError, match="metadata unavailable"), files.preserve_files([target]):
            pytest.fail("external update started without a backup")
    else:
        with pytest.raises(PermissionError, match="metadata unavailable"):
            files.replace_many({target: b"new"})
    assert target.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [target]


def test_rejected_snapshot_never_rolls_back_an_unattempted_write(tmp_path, monkeypatch):
    target = tmp_path.resolve() / "file"
    target.write_bytes(b"user edit")
    before = target.stat()
    stage = files._stage_bytes

    def inaccessible_stage(path, payload):
        staged = stage(path, payload)
        deny_stat_once(monkeypatch, staged)
        return staged

    monkeypatch.setattr(files, "_stage_bytes", inaccessible_stage)
    with pytest.raises(ValueError, match="file changed"):
        files.replace_many({target: b"new"}, expected={target: b"stale"})
    assert target.read_bytes() == b"user edit"
    assert os.path.samestat(before, target.stat())


def test_all_candidates_and_backups_are_staged_before_any_replacement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = (tmp_path / "first", tmp_path / "nested/second")
    first.write_bytes(b"old\r\n\xff")
    first.chmod(0o640)
    original_mode = stat.S_IMODE(first.stat().st_mode)
    if os.name != "nt":
        assert original_mode == 0o640
    original = files._replace_path

    def publish(source: Path, target: Path) -> None:
        if target == first:
            assert list(second.parent.glob(".second.*.tmp"))
            assert list(tmp_path.glob(".first.*.bak"))[0].read_bytes() == b"old\r\n\xff"
        original(source, target)

    monkeypatch.setattr(files, "_replace_path", publish)
    files.replace_many({first: b"new\r\n\xff", second: b"new\x00data"})
    assert first.read_bytes() == b"new\r\n\xff"
    assert second.read_bytes() == b"new\x00data"
    assert stat.S_IMODE(first.stat().st_mode) == original_mode
    assert not list(tmp_path.rglob("*.bak"))


def test_guarded_publication_rejects_retargeted_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second, link = (tmp_path / name for name in ("first", "second", "link"))
    first.write_bytes(b"original")
    second.write_bytes(b"original")
    try:
        link.symlink_to(first)
    except OSError as error:
        if getattr(error, "winerror", None) == 1314:
            pytest.skip(f"native symlink privilege unavailable: {error}")
        raise
    stage_bytes = files._stage_bytes

    def stage(path: Path, payload: bytes) -> Path:
        staged = stage_bytes(path, payload)
        link.unlink()
        link.symlink_to(second)
        return staged

    monkeypatch.setattr(files, "_stage_bytes", stage)
    with pytest.raises(ValueError, match="changed before publication"):
        files.replace_if_unchanged(link, b"original", b"replacement")
    assert link.is_symlink()
    assert link.samefile(second)
    assert first.read_bytes() == second.read_bytes() == b"original"
    assert set(tmp_path.iterdir()) == {first, second, link}


def test_external_update_cannot_begin_if_any_backup_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = tmp_path / "manifest", tmp_path / "lock"
    for path in (first, second):
        path.write_bytes(b"original\r\n")
    original = files._stage_backup

    def fail_second_backup(path: Path) -> Path | None:
        if path == second:
            raise OSError("backup storage unavailable")
        return original(path)

    monkeypatch.setattr(files, "_stage_backup", fail_second_backup)
    with pytest.raises(OSError, match="backup storage unavailable"), files.preserve_files((first, second)):
        pytest.fail("external update began without complete recovery backups")
    assert set(tmp_path.iterdir()) == {first, second}
    assert first.read_bytes() == second.read_bytes() == b"original\r\n"


def test_successful_external_update_removes_backups(tmp_path: Path) -> None:
    first, new = tmp_path / "manifest", tmp_path / "lock"
    first.write_bytes(b"original\r\n")
    with files.preserve_files(iter((first, new))) as originals:
        assert originals == {first: b"original\r\n", new: None}
        backups = set(tmp_path.iterdir()) - {first}
        assert len(backups) == 1
        assert backups.pop().read_bytes() == b"original\r\n"
        first.write_bytes(b"updated\n")
        new.write_bytes(b"new lock\n")
    assert set(tmp_path.iterdir()) == {first, new}
    assert first.read_bytes() == b"updated\n"
    assert new.read_bytes() == b"new lock\n"


def test_replaced_directory_identity_rejects_preflight(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    parent = root / "directory"
    parent.mkdir()
    target = parent / "file"
    verify = files._PathIdentities.verify

    def changed(identities):
        parent.rename(root / "original-directory")
        parent.mkdir()
        verify(identities)

    monkeypatch.setattr(files._PathIdentities, "verify", changed)
    with pytest.raises(ValueError, match="path changed while checking"):
        files._validate_distinct_paths((target,))
    assert not target.exists()
