"""Inert Simple repository metadata for explicitly authorized Python releases."""

import binascii
import re
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import override
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

from packaging.utils import parse_wheel_filename
from packaging.version import Version

from research_repo_tools._registry_requests import read_custom_index
from research_repo_tools.dependency_sources import Artifact, IndexedRelease, SourceProvider, YankedPythonRelease, package_name, string, table
from research_repo_tools.evidence import _load_json

_LIMIT = 1024 * 1024
_SIMPLE_ACCEPT = "application/vnd.pypi.simple.v1+json, application/vnd.pypi.simple.v1+html;q=0.9, text/html;q=0.8"


def _api_minor_version(value: object) -> int:
    if not isinstance(value, str) or re.fullmatch(r"0*1\.[0-9]+", value) is None:
        raise ValueError("unsupported Simple API version: expected a 1.x repository")
    return int(value.partition(".")[2])


def _digest_bytes(value: object) -> bytes | None:
    """Decode a nonempty Simple API hexadecimal digest, preserving strict ASCII syntax."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return binascii.unhexlify(value)
    except ValueError:
        return None


class _SimpleLinks(HTMLParser):
    """Read Simple HTML anchors, preserving the filename and presence of data-yanked."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str, dict[str, object], object, object]] = []
        self.anchor: dict[str, str | None] | None = None
        self.filename = ""

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "base":
            raise ValueError("Simple index base URL overrides are unsupported")
        if tag == "meta" and any(key == "name" and (value or "").lower() == "pypi:repository-version" for key, value in attrs):
            metadata = dict(attrs)
            if len(metadata) != len(attrs):
                raise ValueError("ambiguous Simple API version declaration")
            _api_minor_version(metadata.get("content"))
        if tag == "a":
            attributes = dict(attrs)
            if self.anchor is not None or len(attributes) != len(attrs):
                raise ValueError("ambiguous Simple index link")
            self.anchor = attributes
            self.filename = ""

    @override
    def handle_data(self, data: str) -> None:
        if self.anchor is not None:
            self.filename += data

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.anchor is not None:
            anchor, self.anchor = self.anchor, None
            if "href" not in anchor and not self.filename.strip().endswith(".whl"):
                return
            url, fragment = urldefrag(string(anchor.get("href"), "Simple artifact link"))
            digest = fragment.removeprefix("sha256=") if fragment.startswith("sha256=") else None
            self.links.append((self.filename, url, {"sha256": digest}, None, "data-yanked" in anchor))


def index_wheels(source: IndexedRelease, provider: SourceProvider | None) -> tuple[Artifact, ...]:
    """Authenticate wheel names, origins and hashes on the selected project's Simple page."""
    page = f"{source.url}/{source.package}/"
    payload = read_custom_index(page, limit=_LIMIT, metadata=True, metadata_accept=_SIMPLE_ACCEPT) if provider is None else provider.read(page)
    if not isinstance(payload, bytes) or len(payload) > _LIMIT:
        raise ValueError("Simple index metadata exceeds its byte limit")
    size_required = False
    is_json = payload.lstrip().startswith(b"{")
    if is_json:
        document = table(_load_json(payload, "Simple metadata"), "Simple metadata")
        # Simple clients assume 1.0 when a repository omits its version declaration.
        size_required = _api_minor_version(table(document.get("meta", {}), "Simple metadata version").get("api-version", "1.0")) >= 1
        files = document.get("files")
        if package_name("python", string(document.get("name"), "Simple project")) != source.package or not isinstance(files, list):
            raise ValueError("Simple project identity or file list differs")
        links = []
        for value in files:
            entry = table(value, "Simple file")
            links.append(
                (
                    string(entry.get("filename"), "Simple filename"),
                    string(entry.get("url"), "Simple file URL"),
                    table(entry.get("hashes"), "Simple file hashes"),
                    entry.get("size"),
                    entry.get("yanked", False),
                )
            )
    else:
        parser = _SimpleLinks()
        parser.feed(payload.decode("utf-8"))
        parser.close()
        if parser.anchor is not None:
            raise ValueError("incomplete Simple index link")
        links = parser.links
    result = []
    for filename, href, hashes, size, yanked in links:
        if not filename.endswith(".whl"):
            continue
        name, version, _, _ = parse_wheel_filename(filename)
        if name != source.package or version != Version(source.version):
            continue
        if yanked is not False:
            raise YankedPythonRelease("selected Simple index wheel is yanked or has unknown availability")
        if (size_required or size is not None) and type(size) is not int:
            raise ValueError("Simple index wheel size must be an integer")
        url, fragment = urldefrag(urljoin(page, href))
        if fragment:
            algorithm, separator, checksum = fragment.partition("=")
            digest = _digest_bytes(checksum)
            if not separator or not re.fullmatch(r"[a-z0-9_]+", algorithm) or digest is None or digest != _digest_bytes(hashes.get(algorithm)):
                raise ValueError("Simple index URL hash fragment differs from the declared file hashes")
        if any(c.isspace() or ord(c) < 32 for c in href):
            raise ValueError("Simple index artifact URL contains whitespace or control characters")
        if not is_json and unquote(PurePosixPath(urlsplit(url).path).name) != filename:
            raise ValueError("Simple index filename differs from the artifact URL")
        sha256 = _digest_bytes(hashes.get("sha256"))
        if sha256 is None or len(sha256) != 32:
            raise ValueError("Simple wheel SHA-256 must contain 64 hexadecimal digits")
        result.append(Artifact(filename, url, sha256.hex(), size, source))
    if not result or len({item.filename for item in result}) != len(result) or len({item.url for item in result}) != len(result):
        raise ValueError("Simple index has no unambiguous wheels for the selected package and version")
    return tuple(result)
