"""Construct small wheel archives for installed consumer fixtures."""

import io
import zipfile


def fixture_wheel(name: str, version: str, tag: str, *, module: bytes = b'raise RuntimeError("consumer input must remain inert")\r\n') -> bytes:
    package = name.replace("-", "_")
    dist = f"{package}-{version}.dist-info"
    members = {
        f"{package}/__init__.py": module,
        f"{dist}/METADATA": f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n".encode(),
        f"{dist}/WHEEL": f"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: {tag}\n".encode(),
    }
    members[f"{dist}/RECORD"] = "".join(f"{path},,\n" for path in (*members, f"{dist}/RECORD")).encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, payload in members.items():
            archive.writestr(path, payload)
    return buffer.getvalue()
