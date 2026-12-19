"""Prebuilt-tool provenance, portable asset mapping and atomic publication."""

import hashlib
import io
import json
import os
import tarfile
import urllib.error
import zipfile
from email.message import Message
from pathlib import Path

import pytest

from research_repo_tools import config, release_credentials, toolchain_config
from research_repo_tools import prebuilt_tools as prebuilt
from research_repo_tools.toolchain_config import BinaryTool
from tests.doubles import Recorder, attribute, expected_call, raises, returns, substitute


def test_failed_release_lookup_closes_response_before_wrapping():
    body = io.BytesIO(b"service unavailable")
    error = urllib.error.HTTPError("https://api.github.com/", 503, "unavailable", Message(), body)
    with substitute("urllib.request.OpenerDirector.open", raises(error)):
        with pytest.raises(RuntimeError, match="binary release lookup failed"):
            prebuilt.release_metadata("osv-scanner", "v2.6.0")
    assert body.closed


def test_release_lookup_preserves_and_redacts_http_and_close_failures(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "lookup-secret")
    monkeypatch.setenv("GH_TOKEN", "cleanup-secret")
    with io.BytesIO(b"service unavailable") as body:
        error = urllib.error.HTTPError("https://api.github.com/", 503, "unavailable lookup-secret", Message(), body)
        with (
            substitute("urllib.request.OpenerDirector.open", raises(error)),
            attribute(error, "close", Recorder(raises(OSError("close failed cleanup-secret")))) as close,
            pytest.raises(RuntimeError, match="binary release lookup failed") as caught,
        ):
            prebuilt.release_metadata("osv-scanner", "v2.6.0")
        assert close.calls == [expected_call()]
    message = str(caught.value)
    assert "HTTP Error 503" in message
    assert "close failed" in message
    assert message.count("[REDACTED]") == 2
    assert "lookup-secret" not in message
    assert "cleanup-secret" not in message


@pytest.mark.parametrize(
    "github_token,gh_token,expected",
    [
        (None, None, None),
        ("", "", None),
        (None, "fallback-token", "fallback-token"),
        ("", "fallback-token", "fallback-token"),
        ("preferred-token", "fallback-token", "preferred-token"),
    ],
)
def test_release_metadata_authentication_precedence(monkeypatch, github_token, gh_token, expected):
    for name, value in (("GITHUB_TOKEN", github_token), ("GH_TOKEN", gh_token)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    def open_request(request, *, timeout):
        assert request.full_url == "https://api.github.com/repos/google/osv-scanner/releases/tags/v2.6.0"
        assert timeout == 30
        assert request.get_header("Accept") == "application/vnd.github+json"
        assert request.get_header("Authorization") == (f"Bearer {expected}" if expected else None)
        assert "Authorization" not in request.headers  # urllib copies these headers when redirecting.
        return io.BytesIO(json.dumps({"draft": False, "prerelease": False, "tag_name": "v2.6.0"}).encode())

    monkeypatch.setattr(prebuilt, "open_https", open_request)
    assert prebuilt.release_metadata("osv-scanner", "v2.6.0")["tag_name"] == "v2.6.0"


@pytest.mark.parametrize(
    "host,gitleaks,osv",
    [
        ("aarch64-apple-darwin", "gitleaks_8.30.1_darwin_arm64.tar.gz", "osv-scanner_darwin_arm64"),
        ("aarch64-pc-windows-msvc", "gitleaks_8.30.1_windows_arm64.zip", "osv-scanner_windows_arm64.exe"),
        ("aarch64-unknown-linux-gnu", "gitleaks_8.30.1_linux_arm64.tar.gz", "osv-scanner_linux_arm64"),
        ("x86_64-apple-darwin", "gitleaks_8.30.1_darwin_x64.tar.gz", "osv-scanner_darwin_amd64"),
        ("x86_64-pc-windows-msvc", "gitleaks_8.30.1_windows_x64.zip", "osv-scanner_windows_amd64.exe"),
        ("x86_64-unknown-linux-gnu", "gitleaks_8.30.1_linux_x64.tar.gz", "osv-scanner_linux_amd64"),
    ],
)
def test_assets(host, gitleaks, osv):
    assert prebuilt.asset_name(BinaryTool("gitleaks", "8.30.1"), host) == gitleaks
    assert prebuilt.asset_name(BinaryTool("osv-scanner", "2.6.0"), host) == osv


def test_unsupported_host():
    with pytest.raises(ValueError, match="unsupported"):
        prebuilt.asset_name(BinaryTool("gitleaks", "8.30.1"), "x86_64-unknown-linux-musl")


def test_child_environment_removes_case_insensitive_release_variables_only():
    source = {"Github_Token": "github", "gh_token": "gh", "PATH": "native paths", "SDKROOT": "native sdk", "UV_INDEX_PASSWORD": "private index"}
    original = source.copy()
    assert release_credentials.environment(source) == {"PATH": "native paths", "SDKROOT": "native sdk", "UV_INDEX_PASSWORD": "private index"}
    assert source == original


def test_exact_config(tmp_path):
    (tmp_path / "pyproject.toml").write_bytes(b'[project]\nrequires-python=">=3.15"\n[tool.uv]\nrequired-version="==0.12.19"\n')
    (tmp_path / ".python-version").write_bytes(b"3.15\n")
    for value in ("latest", "^8.30.1", "08.30.1", "8.30.1-rc.1"):
        with pytest.raises(ValueError, match="exact stable"):
            toolchain_config.load(config.parse({"toolchain": {"binaries": {"gitleaks": value}}}, root=tmp_path))
    result = toolchain_config.load(config.parse({"toolchain": {"binaries": {"gitleaks": "8.30.1"}}}, root=tmp_path))
    assert result.binaries == (BinaryTool("gitleaks", "8.30.1"),)


def release(tool, host, payload):
    name = prebuilt.asset_name(tool, host)
    return {
        "assets": [
            {
                "name": name,
                "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
                "browser_download_url": f"https://github.com/{prebuilt.REPOSITORIES[tool.name]}/releases/download/v{tool.version}/{name}",
            }
        ]
    }


@pytest.mark.parametrize("failure", ["checksum", "version", "missing-digest", "duplicate", "url"])
def test_failed_install_preserves_previous(tmp_path, failure):
    tool = BinaryTool("osv-scanner", "2.6.0")
    host = "x86_64-pc-windows-msvc"
    payload = b"model executable bytes"
    metadata = release(tool, host, payload)
    if failure == "missing-digest":
        metadata["assets"][0].pop("digest")
    elif failure == "duplicate":
        metadata["assets"] *= 2
    elif failure == "url":
        metadata["assets"][0]["browser_download_url"] = "https://example.org/other"
    target = tmp_path / "bin/osv-scanner.exe"
    target.parent.mkdir()
    target.write_bytes(b"old executable")

    def download(_url, destination, **kwargs):
        assert kwargs["expected_sha256"] == hashlib.sha256(payload).hexdigest()
        if failure == "checksum":
            raise ValueError("checksum mismatch")
        destination.write_bytes(payload)

    with (
        attribute(prebuilt, "release_metadata", returns(metadata)),
        attribute(prebuilt, "download_asset", download),
        attribute(prebuilt, "version_at", Recorder(returns("0.0.0"))) as probe,
        pytest.raises(ValueError),
    ):
        prebuilt.install(tool, host, target, cwd=tmp_path, env=dict(os.environ))
    assert target.read_bytes() == b"old executable"
    if failure != "version":
        assert not probe.calls


def test_archive_safety_precedes_execution(tmp_path):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        member = tarfile.TarInfo("../escape")
        member.size = 1
        archive.addfile(member, io.BytesIO(b"x"))
    payload = stream.getvalue()
    with tarfile.open(fileobj=io.BytesIO(payload)) as stored:
        assert stored.getnames() == ["../escape"]
    tool = BinaryTool("gitleaks", "8.30.1")
    host = "aarch64-apple-darwin"
    with (
        attribute(prebuilt, "release_metadata", returns(release(tool, host, payload))),
        attribute(prebuilt, "download_asset", lambda _url, destination, **_: destination.write_bytes(payload)),
        attribute(prebuilt, "version_at", Recorder()) as probe,
        pytest.raises(ValueError, match="unsafe"),
    ):
        prebuilt.install(tool, host, tmp_path / "bin/gitleaks", cwd=tmp_path, env={})
    assert not probe.calls
    assert not (tmp_path / "bin/gitleaks").exists()


@pytest.mark.parametrize("host", ["aarch64-apple-darwin", "x86_64-pc-windows-msvc"])
def test_verified_binary_published(tmp_path, host):
    tool = BinaryTool("osv-scanner", "2.6.0")
    payload = b"verified"
    windows = host == "x86_64-pc-windows-msvc"
    target = tmp_path / "bin" / ("osv-scanner.exe" if windows else "osv-scanner")
    chmod = Recorder(Path.chmod)
    with (
        attribute(prebuilt, "release_metadata", returns(release(tool, host, payload))),
        attribute(prebuilt, "download_asset", lambda _url, destination, **_: destination.write_bytes(payload)),
        attribute(prebuilt, "version_at", Recorder(returns(tool.version))) as probe,
        attribute(Path, "chmod", lambda path, mode: chmod(path, mode)),
    ):
        prebuilt.install(tool, host, target, cwd=tmp_path, env={})
    assert target.read_bytes() == payload
    if windows:
        assert not chmod.calls
    else:
        assert chmod.calls == [expected_call(probe.calls[-1].args[0], 0o700)]


@pytest.mark.parametrize(
    "name,host",
    [("dprint", "aarch64-apple-darwin"), ("dprint", "x86_64-pc-windows-msvc"), ("rumdl", "x86_64-unknown-linux-gnu"), ("rumdl", "x86_64-pc-windows-msvc")],
)
def test_formatter_archive_install_uses_upstream_checksum_and_tag(tmp_path, monkeypatch, name, host):
    tool = BinaryTool(name, "0.1.2")
    asset = prebuilt.asset_name(tool, host)
    binary = name + (".exe" if "windows" in host else "")
    stream = io.BytesIO()
    if asset.endswith(".zip"):
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr(binary, b"verified binary")
    else:
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            member = tarfile.TarInfo(f"release/{binary}")
            member.size = len(b"verified binary")
            archive.addfile(member, io.BytesIO(b"verified binary"))
    payload = stream.getvalue()
    metadata = release(tool, host, payload)
    if name == "dprint":
        metadata["assets"][0]["browser_download_url"] = metadata["assets"][0]["browser_download_url"].replace("/v0.1.2/", "/0.1.2/")
    target = tmp_path / "bin" / binary

    def download(url, path, **kwargs):
        assert url == metadata["assets"][0]["browser_download_url"]
        assert kwargs["expected_sha256"] == hashlib.sha256(payload).hexdigest()
        path.write_bytes(payload)

    monkeypatch.setattr(prebuilt, "release_metadata", lambda *_: metadata)
    monkeypatch.setattr(prebuilt, "download_asset", download)
    monkeypatch.setattr(prebuilt, "version_at", lambda *_, **__: "0.1.2")
    prebuilt.install(tool, host, target, cwd=tmp_path, env={})
    assert target.read_bytes() == b"verified binary"


def test_binary_and_cargo_ownership_is_unambiguous(tmp_path):
    (tmp_path / "pyproject.toml").write_bytes(b'[tool.uv]\nrequired-version="==0.12.19"\n')
    (tmp_path / ".python-version").write_bytes(b"3.15\n")
    (tmp_path / "rust-toolchain.toml").write_bytes(b'[toolchain]\nchannel="1.98.0"\n')
    settings = config.parse({"toolchain": {"cargo": {"dprint": "0.60.1"}, "binaries": {"dprint": "0.60.1"}}}, root=tmp_path)
    with pytest.raises(ValueError, match="ownership is ambiguous"):
        toolchain_config.load(settings)


def test_dprint_release_uses_unprefixed_upstream_tag(monkeypatch):
    def request(req, **_):
        assert req.full_url.endswith("/dprint/dprint/releases/tags/0.60.1")
        return io.BytesIO(b'{"draft":false,"prerelease":false,"tag_name":"0.60.1"}')

    monkeypatch.setattr(prebuilt, "open_https", request)
    assert prebuilt.release_metadata("dprint", "v0.60.1")["tag_name"] == "0.60.1"


@pytest.mark.parametrize(
    "name,host,expected",
    [
        ("dprint", "aarch64-apple-darwin", "dprint-aarch64-apple-darwin.zip"),
        ("dprint", "x86_64-apple-darwin", "dprint-x86_64-apple-darwin.zip"),
        ("dprint", "aarch64-unknown-linux-gnu", "dprint-aarch64-unknown-linux-gnu.zip"),
        ("dprint", "x86_64-unknown-linux-gnu", "dprint-x86_64-unknown-linux-gnu.zip"),
        ("dprint", "aarch64-pc-windows-msvc", "dprint-aarch64-pc-windows-msvc.zip"),
        ("dprint", "x86_64-pc-windows-msvc", "dprint-x86_64-pc-windows-msvc.zip"),
        ("rumdl", "aarch64-apple-darwin", "rumdl-v0.1.2-aarch64-apple-darwin.tar.gz"),
        ("rumdl", "x86_64-apple-darwin", "rumdl-v0.1.2-x86_64-apple-darwin.tar.gz"),
        ("rumdl", "aarch64-unknown-linux-gnu", "rumdl-v0.1.2-aarch64-unknown-linux-gnu.tar.gz"),
        ("rumdl", "x86_64-unknown-linux-gnu", "rumdl-v0.1.2-x86_64-unknown-linux-gnu.tar.gz"),
        ("rumdl", "x86_64-pc-windows-msvc", "rumdl-v0.1.2-x86_64-pc-windows-msvc.zip"),
    ],
)
def test_formatter_asset_names_have_independent_platform_expectations(name, host, expected):
    assert prebuilt.asset_name(BinaryTool(name, "0.1.2"), host) == expected


def test_rumdl_windows_arm64_requires_cargo():
    with pytest.raises(ValueError, match="explicit Cargo owner"):
        prebuilt.asset_name(BinaryTool("rumdl", "0.1.2"), "aarch64-pc-windows-msvc")


@pytest.mark.parametrize("name,tag", [("dprint", "v0.60.1"), ("rumdl", "0.2.78"), ("gitleaks", "8.30.1"), ("osv-scanner", "2.6.0")])
def test_latest_release_requires_repository_tag_convention(monkeypatch, name, tag):
    monkeypatch.setattr(prebuilt, "open_https", lambda *_, **__: io.BytesIO(json.dumps({"draft": False, "prerelease": False, "tag_name": tag}).encode()))
    with pytest.raises(ValueError, match="binary release tag mismatch"):
        prebuilt.release_metadata(name, "latest")
