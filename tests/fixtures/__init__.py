"""Shared inputs and provider models for checkout and installed consumer tests."""

import errno
import http.client
import importlib.util
import io
import os
import shutil
import socket
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

from tests.doubles import attribute, returns


def http_response(url: str, payload: bytes) -> http.client.HTTPResponse:
    """Parse the supplied HTTP bytes with the real response framing code."""
    with socket.socket() as transport, attribute(socket.socket, "makefile", returns(io.BytesIO(payload))):
        response = http.client.HTTPResponse(transport)
        response.url = url
        response.begin()
        return response


def load_script(path: Path) -> ModuleType:
    """Load a fresh repository script for one test without sharing module state."""
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def snapshot(root: Path) -> dict[str, bytes]:
    """Capture exact file bytes by portable paths relative to the fixture root."""
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@contextmanager
def deny_scan(directory: Path) -> Generator[None]:
    """Model an unreadable directory independently of host permissions and user privileges."""
    assert directory.is_dir()
    scandir = os.scandir

    def scan(path):
        if isinstance(path, (str, os.PathLike)) and Path(path) == directory:
            raise PermissionError(errno.EACCES, "denied inventory", str(directory))
        return scandir(path)

    with attribute(os, "scandir", scan):
        yield


@contextmanager
def directory_alias(target: Path, alias: Path) -> Generator[None]:
    """Exercise native directory aliases where available, or model their samefile identity."""
    assert target.is_dir(), f"missing target directory: {target}"
    if alias.exists():
        assert alias.samefile(target), f"{alias} exists but refers to a different directory than {target}"
        yield
        return

    alias.mkdir()
    samefile = Path.samefile

    def identity(path: Path, other: Path | str) -> bool:
        peer = Path(other)
        return (path == alias and peer == target) or (path == target and peer == alias) or samefile(path, other)

    try:
        with attribute(Path, "samefile", identity):
            yield
    finally:
        if alias.exists():
            shutil.rmtree(alias)
