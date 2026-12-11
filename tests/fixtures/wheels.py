"""Construct small wheel archives for installed consumer fixtures."""

import base64
import hashlib
import io
import zipfile


class WheelResponse(io.BytesIO):
    """Expose a wheel payload as a successful HTTP response at the supplied URL."""

    status = 200

    def __init__(self, url: str, data: bytes) -> None:
        super().__init__(data)
        self.url = url


def fixture_wheel(
    name: str,
    version: str,
    tag: str,
    *,
    module: bytes = b'raise RuntimeError("consumer input must remain inert")\r\n',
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
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, payload in members.items():
            archive.writestr(path, payload)
    return buffer.getvalue()
