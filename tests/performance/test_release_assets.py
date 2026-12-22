"""Inert release payloads and modeled authenticated GitHub failures/retries."""

import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from research_repo_tools import release_assets as assets
from research_repo_tools.evidence import deterministic_json
from tests.fixtures import FIXTURES
from tests.fixtures.process_command import COMMAND


def release(**kwargs) -> assets.GitHubRelease:
    return replace(assets.GitHubRelease("owner/repo", "v1.0.0", 42, True, False, False, ()), **kwargs)


def test_lookup_resolves_draft_by_database_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def gh(root, args):
        calls.append(args)
        if args[0] == "release":
            return deterministic_json({"databaseId": 42, "tagName": "v1.0.0"})
        if "--paginate" in args:
            return deterministic_json([[]])
        assert args == ["api", "repos/owner/repo/releases/42"]
        return deterministic_json(
            {
                "id": 42,
                "tag_name": "v1.0.0",
                "draft": True,
                "immutable": False,
                "prerelease": False,
                "assets": [],
                "name": None,
                "url": "https://api.github.com/repos/owner/repo/releases/42",
            }
        )

    monkeypatch.setattr(assets, "_gh", gh)
    assert assets.lookup_release(tmp_path, "owner/repo", "v1.0.0") == release()
    assert calls[0] == ["release", "view", "v1.0.0", "--repo", "owner/repo", "--json", "databaseId,tagName"]


def test_download_rejects_false_size_without_publishing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(assets, "lookup_release", lambda *args: release(draft=False, assets=(("baseline.tar.gz", 8, 5, None),)))
    monkeypatch.setattr(assets, "_download", lambda *args: b"changed payload")
    destination = tmp_path / "asset"
    with pytest.raises(ValueError, match="size differs"):
        assets.download_release_asset(tmp_path, "owner/repo", "v1.0.0", "baseline.tar.gz", destination)
    assert not destination.exists()


def use_download_child(monkeypatch: pytest.MonkeyPatch, *args: str, script: str = COMMAND) -> None:
    """Replace gh while preserving the downloader's native pipe and deadline."""
    popen = subprocess.Popen
    monkeypatch.setattr(assets, "resolve_executable", lambda *args, **kwargs: Path(sys.executable))
    # The downloader can kill this stdlib-only gh stand-in mid-exit. Avoid
    # starting site hooks that could leave a half-written coverage database.
    monkeypatch.setattr(assets.subprocess, "Popen", lambda command, **kwargs: popen([sys.executable, "-I", "-S", script, *args], **kwargs))


def test_asset_download_preserves_exact_bytes_at_limit(tmp_path, monkeypatch):
    payload = b"\x00\r\n\xff" * 65536
    use_download_child(monkeypatch, "stdout", b"\x00\r\n\xff".hex(), "65536")
    assert assets._download_once(tmp_path, "owner/repo", 3, len(payload), 10, None) == payload


def test_asset_deadline_does_not_wait_for_descendant_stdout(tmp_path, monkeypatch, held_stream):
    use_download_child(monkeypatch, "descendant", str(held_stream), "stdout", "success", "", script=str(FIXTURES / "process_stream.py"))
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        assets._download_once(tmp_path, "owner/repo", 3, 10, 2, None)
    assert (held_stream / "ready").is_file()
    assert time.monotonic() - start < 5


@pytest.mark.parametrize(
    "args,error",
    [
        (("stdout", b"x".hex(), "11"), ValueError),
        (("streams", "partial", "7"), subprocess.CalledProcessError),
        (("sleep", "30"), subprocess.TimeoutExpired),
    ],
)
def test_download_transport_bounds_output_and_rejects_partial_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: tuple[str, ...], error) -> None:
    use_download_child(monkeypatch, *args)
    # Only the deliberate sleeping child should race a short deadline.
    timeout = 0.3 if error is subprocess.TimeoutExpired else 10
    with pytest.raises(error) as failure:
        assets._download(tmp_path, "owner/repo", 3, 10, timeout=timeout)
    if error is subprocess.CalledProcessError:
        assert failure.value.returncode == 7
    elif error is ValueError:
        assert "exceeds the archive byte limit" in str(failure.value)
