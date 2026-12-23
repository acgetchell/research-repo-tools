"""Byte-exact ZIP archives and wheel fixtures for consumer tests."""

import base64
import hashlib
import io
import zipfile
from collections.abc import Iterable
from pathlib import Path

from tests.fixtures import FIXTURES

# Exercise exact CRLF payloads regardless of the source checkout's newlines.
INERT_MODULE = (FIXTURES / "must_not_run.py").read_text(encoding="utf-8").replace("\n", "\r\n").encode()


class WheelResponse(io.BytesIO):
    """Expose a wheel payload as a successful HTTP response at the supplied URL."""

    status = 200

    def __init__(self, url: str, data: bytes) -> None:
        super().__init__(data)
        self.url = url


def write_site_packages(site: Path, files: dict[str, bytes]) -> None:
    """Materialize the installed files of a synthetic distribution."""
    for name, payload in files.items():
        target = site / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)


def zip_bytes(entries: Iterable[tuple[str, bytes]], *, date_time=(1980, 1, 1, 0, 0, 0)) -> bytes:
    """Write ordered members with a fixed timestamp and check their original names."""
    buffer = io.BytesIO()
    names = []
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, payload in entries:
            names.append(name)
            # Assign after construction so ZipInfo preserves backslashes and NULs on every platform.
            member = zipfile.ZipInfo(date_time=date_time)
            member.filename = name
            archive.writestr(member, payload)
    with zipfile.ZipFile(buffer) as archive:
        assert [member.orig_filename for member in archive.infolist()] == names, "ZIP fixture changed its member names"
    return buffer.getvalue()


def write_metadata_wheel(
    directory: Path, name: str, version: str, requires: tuple[str, ...] = (), *, requires_python: str = ">=3.15", extras: tuple[str, ...] = ()
) -> Path:
    """Write a metadata-only wheel for offline dependency resolution."""
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"{name.replace('-', '_')}-{version}"
    path = directory / f"{stem}-py3-none-any.whl"
    metadata = (
        f"Metadata-Version: 2.3\nName: {name}\nVersion: {version}\nRequires-Python: {requires_python}\n"
        + "".join(f"Provides-Extra: {item}\n" for item in extras)
        + "".join(f"Requires-Dist: {item}\n" for item in requires)
    )
    entries = [
        (f"{stem}.dist-info/METADATA", metadata.encode()),
        (f"{stem}.dist-info/WHEEL", b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"),
        (f"{stem}.dist-info/RECORD", b""),
    ]
    path.write_bytes(zip_bytes(entries))
    return path


def fixture_wheel(
    name: str,
    version: str,
    tag: str,
    *,
    module: bytes = INERT_MODULE,
    resources: dict[str, bytes] | None = None,
    requires: tuple[str, ...] = (),
    entry_points: str | None = None,
) -> bytes:
    """Build a wheel with matching RECORD hashes and a default module that raises if imported."""
    package = name.replace("-", "_")
    dist = f"{package}-{version}.dist-info"
    members = {
        f"{package}/__init__.py": module,
        f"{dist}/METADATA": f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n".encode(),
        f"{dist}/WHEEL": f"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: {tag}\n".encode(),
    }
    for requirement in requires:
        members[f"{dist}/METADATA"] += f"Requires-Dist: {requirement}\n".encode()
    if entry_points is not None:
        members[f"{dist}/entry_points.txt"] = entry_points.encode()
    members.update({f"{package}/{path}": payload for path, payload in (resources or {}).items()})
    record = []
    for path, payload in members.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode("ascii")
        record.append(f"{path},sha256={digest},{len(payload)}\n")
    record.append(f"{dist}/RECORD,,\n")
    members[f"{dist}/RECORD"] = "".join(record).encode()
    return zip_bytes(members.items())
