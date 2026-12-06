"""Inert installed-distribution observation; never start a consumer interpreter."""

import base64
import csv
import hashlib
import os
import re
import stat
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from email.message import Message
from email.parser import Parser
from functools import lru_cache
from importlib.machinery import PathFinder
from importlib.metadata import Distribution, DistributionFinder, MetadataNotFound, PathDistribution
from itertools import chain
from pathlib import Path, PurePosixPath, PureWindowsPath
from sys import modules
from typing import BinaryIO, cast

from research_repo_tools._dependency_limits import (
    ARCHIVE_SECONDS,
    CHUNK_BYTES,
    MAX_BUFFERED_BYTES,
    MAX_INSTALLED_BYTES,
    MAX_INSTALLED_FILES,
    MAX_PATH_BYTES,
    MAX_RECORD_BYTES,
    MAX_RECORD_ROW_BYTES,
    MAX_RECORD_ROWS,
    MAX_SITE_ENTRIES,
    MIB,
    NATIVE_WHEEL,
    InstalledLimits,
    check_limit,
    count_inventory,
    count_work,
    verification_budget,
)
from research_repo_tools._wheel_archive import check_deadline, open_zip_index, read_zip_end

# Legacy ceiling for runtime bundles and explicit byte-only calls.
MAX_NATIVE_BYTES = MAX_BUFFERED_BYTES


def _metadata_path(dist: Distribution) -> Path:
    # importlib.metadata exposes read_text/files but neither supports a read limit.
    # Only a filesystem PathDistribution has a metadata directory we can bound.
    path = getattr(dist, "_path", None)
    if not isinstance(dist, PathDistribution) or not isinstance(path, Path):
        raise ValueError("installed provenance requires filesystem distribution metadata")
    if path.is_symlink() or path.is_junction():
        raise ValueError(f"{path.name}: installed metadata directory must not be a link")
    return path


@contextmanager
def _open_regular(path: Path, diagnostic: str, *, missing: str | None = None) -> Generator[BinaryIO]:
    """Read the regular file identified by the path, through one checked descriptor."""
    try:
        before = path.stat()
    except FileNotFoundError as error:
        if path.is_symlink():
            raise ValueError(diagnostic) from error
        if missing is not None:
            raise ValueError(missing) from error
        raise
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(diagnostic)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError as error:
        raise ValueError(f"{diagnostic} (changed before opening)") from error
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            raise ValueError(f"{diagnostic} (changed before reading)")
        yield stream
        try:
            after = path.stat()
        except FileNotFoundError as error:
            raise ValueError(f"{diagnostic} (changed while reading)") from error
        if not os.path.samestat(opened, after) or (opened.st_size, opened.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError(f"{diagnostic} (changed while reading)")


# RFC 822-style metadata allows LF, CRLF or CR. A blank line ends the headers.
_HEADER_END = re.compile(rb"(?:\r\n|\r(?!\n)|\n){2}")


def _read_discovery_headers(stream: BinaryIO, package: str, leaf: str) -> bytes:
    data = bytearray()
    while chunk := stream.read(min(8192, MIB + 1 - len(data))):
        count_inventory(package, 0, len(chunk))
        start = max(0, len(data) - 3)
        data.extend(chunk)
        if data.startswith((b"\r", b"\n")):
            return b""
        end = _HEADER_END.search(data, start)
        if end:
            del data[end.end() :]
            break
    check_limit(package, f"installed.{leaf}_bytes", len(data), MIB)
    return bytes(data)


def _read_metadata(directory: Path, leaf: str, *, headers_only: bool = False) -> bytes | None:
    try:
        with _open_regular(directory / leaf, f"{directory.name}: installed metadata requires a regular {leaf}") as stream:
            if headers_only:
                return _read_discovery_headers(stream, directory.name, leaf)
            data = stream.read(MIB + 1)
    except FileNotFoundError:
        return None
    check_limit(directory.name, f"installed.{leaf}_bytes", len(data), MIB)
    count_inventory(directory.name, 0, len(data))
    return data


def _metadata_headers(path: Path, *, discovery: bool = False) -> Message:
    if path.is_dir():
        metadata = _read_metadata(path, "METADATA", headers_only=discovery)
        if metadata is None and (path.suffix.lower() == ".egg-info" or path.name.upper() == "EGG-INFO"):
            metadata = _read_metadata(path, "PKG-INFO", headers_only=discovery)
    elif discovery and path.suffix.lower() == ".egg-info" and path.is_file():
        # Older installers wrote PKG-INFO directly into a single .egg-info file.
        # Its Name participates in discovery, but it cannot provide a RECORD.
        metadata = _read_metadata(path.parent, path.name, headers_only=True)
    else:
        raise ValueError(f"{path.name}: installed metadata requires a directory")
    if metadata is None:
        raise MetadataNotFound(path.name)
    return Parser().parsestr(metadata.decode("utf-8"), headersonly=True)


def _identity(directory: Path) -> tuple[str, str]:
    headers = _metadata_headers(directory)
    if len(headers.get_all("Name", [])) != 1 or len(headers.get_all("Version", [])) != 1:
        raise ValueError("installed distribution requires a package name and version, each declared exactly once")
    name, version = headers.get("Name"), headers.get("Version")
    if name in (None, "") or version in (None, "") or re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", name) is None:
        raise ValueError("installed distribution requires a package name and version")
    return _normalized(name), version


def _valid_record_hash(field: str) -> bool:
    algorithm, _, encoded = field.partition("=")
    if algorithm not in hashlib.algorithms_guaranteed or not encoded or "+" in encoded or "/" in encoded:
        return False
    try:
        digest = base64.b64decode(encoded, altchars=b"-_", validate=True, padded=False, canonical=True)
    except ValueError:
        return False
    size = hashlib.new(algorithm, usedforsecurity=False).digest_size
    if algorithm in {"blake2b", "blake2s"}:
        return 0 < len(digest) <= size
    # SHAKE uses a caller-selected output length and reports digest_size zero.
    return size == 0 or len(digest) == size


def _link_spellings(parent: str) -> dict[PureWindowsPath, str | None]:
    """Index link names in a bounded directory without opening their targets."""
    names: dict[PureWindowsPath, str | None] = {}
    for candidate in site_entries(Path(parent)):
        if candidate.is_symlink():
            key = PureWindowsPath(candidate.name)
            names[key] = None if key in names else candidate.name
    return names


def _windows_record_spelling(site: Path, physical_site: Path, entry: PurePosixPath, links: Callable[[str], dict[PureWindowsPath, str | None]]) -> PurePosixPath:
    """Use the on-disk case only when every differently spelled component names the same object."""
    target = site / entry
    try:
        if target.is_symlink():
            parent = target.parent.resolve(strict=True)
            actual = parent.relative_to(physical_site) / (links(str(parent)).get(PureWindowsPath(entry.name)) or entry.name)
        else:
            actual = target.resolve(strict=True).relative_to(physical_site)
    except ValueError:
        return entry
    spelling = PurePosixPath(actual.as_posix())
    if spelling == entry or PureWindowsPath(spelling) != PureWindowsPath(entry):
        return entry
    # Resolution may traverse a link. Never substitute a distinct link, junction,
    # or file on a Windows directory that supports case-sensitive names.
    declared = observed = site
    for original, physical in zip(entry.parts, spelling.parts, strict=True):
        declared /= original
        observed /= physical
        if original != physical and not os.path.samestat(declared.lstat(), observed.lstat()):
            return entry
    return spelling


def _records(directory: Path, package: str) -> Iterator[PurePosixPath]:
    path = directory / "RECORD"
    site = directory.parent
    physical_site = site.resolve(strict=True) if os.name == "nt" else None
    # RECORD rows commonly group siblings. Retain at most one directory per pass.
    links = lru_cache(maxsize=1)(_link_spellings)
    with _open_regular(path, f"{package}: installed RECORD requires a regular file", missing=f"{package}: installed RECORD is missing") as stream:
        check_limit(package, "installed.record_bytes", os.fstat(stream.fileno()).st_size, MAX_RECORD_BYTES)
        total = row_size = 0

        def lines() -> Iterator[str]:
            nonlocal total, row_size
            while line := stream.readline(min(MAX_RECORD_BYTES - total, MAX_RECORD_ROW_BYTES - row_size) + 1):
                total += len(line)
                row_size += len(line)
                check_limit(package, "installed.record_bytes", total, MAX_RECORD_BYTES)
                check_limit(package, "installed.record_row_bytes", row_size, MAX_RECORD_ROW_BYTES)
                yield line.decode("utf-8")

        try:
            for count, row in enumerate(csv.reader(lines(), strict=True), 1):
                check_limit(package, "installed.record_rows", count, MAX_RECORD_ROWS)
                count_inventory(package, 1, row_size)
                row_size = 0
                if len(row) != 3 or not row[0]:
                    raise ValueError(f"{package}: invalid installed RECORD row")
                check_limit(package, "installed.path_bytes", len(row[0].encode("utf-8")), MAX_PATH_BYTES)
                entry = PurePosixPath(row[0].replace(os.sep, "/"))
                if "\x00" in row[0] or entry.is_absolute() or PureWindowsPath(str(entry)).drive or "\\" in str(entry) or not entry.parts:
                    raise ValueError(f"{package}: installed RECORD contains an unsafe path")
                # Keep importlib's installed-files semantics. Missing wheel payloads
                # still fail the archive comparison; absent paths cannot claim ownership.
                if (row[1] and not _valid_record_hash(row[1])) or (row[2] and not (row[2].isascii() and row[2].isdecimal())):
                    raise ValueError(f"{package}: invalid installed RECORD hash or size")
                if (site / entry).exists():
                    yield _windows_record_spelling(site, physical_site, entry, links) if physical_site is not None and ".." not in entry.parts else entry
        except csv.Error as error:
            raise ValueError(f"{package}: invalid installed RECORD") from error


def _normalized(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


@dataclass(frozen=True, slots=True, init=False)
class DistributionSnapshot:
    """Parsed metadata for one observation pass, not durable filesystem proof.

    Identity and safe RECORD paths are captured together and cannot be changed
    independently. File bytes remain live; a later pass loads new snapshots.
    """

    name: str
    version: str
    location: Path
    metadata_root: str
    records: tuple[PurePosixPath, ...]
    direct_url: str | None
    wheel: str | None

    def __init__(self, dist: Distribution) -> None:
        directory = _metadata_path(dist)
        name, version = _identity(directory)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "version", version)
        object.__setattr__(self, "location", Path(str(dist.locate_file(""))))
        object.__setattr__(self, "metadata_root", directory.name)
        object.__setattr__(self, "records", tuple(_records(directory, name)))
        for field, leaf in (("direct_url", "direct_url.json"), ("wheel", "WHEEL")):
            data = _read_metadata(directory, leaf)
            object.__setattr__(self, field, None if data is None else data.decode("utf-8"))


def site_entries(site: Path) -> Iterator[os.DirEntry[str]]:
    """Bound enumeration before accumulating site roots or distribution identities."""
    with os.scandir(site) as entries:
        for count, entry in enumerate(entries, 1):
            check_limit(site.name, "installed.site_entries", count, MAX_SITE_ENTRIES)
            count_work(site.name, entries=1)
            yield entry


def _site_distributions(paths: tuple[Path, ...]) -> Iterator[PathDistribution]:
    for site in paths:
        for entry in site_entries(site):
            if entry.name.lower().endswith((".dist-info", ".egg-info")) or (site.suffix.lower() == ".egg" and entry.name.upper() == "EGG-INFO"):
                yield PathDistribution(Path(entry.path))


def _check_runtime_zip(site: Path, requested: frozenset[str], prefix: str = "") -> None:
    """Inspect one stable copy of a live ZIP, keeping the private wheel download path separate."""
    with _open_regular(site, f"{site.name}: runtime ZIP requires a regular file") as source:
        deadline = time.monotonic() + ARCHIVE_SECONDS
        size = os.fstat(source.fileno()).st_size
        end = read_zip_end(site.name, source, size)
        check_deadline(site.name, deadline)
        if end is None:
            return
        if ".." in PurePosixPath(prefix).parts:
            raise ValueError(f"{site.name}: ambiguous runtime ZIP search prefix")
        limit = NATIVE_WHEEL.download_bytes
        check_limit(site.name, "runtime.zip_bytes", size, limit)
        source.seek(0)
        with tempfile.TemporaryFile("w+b") as temporary:
            snapshot = cast(BinaryIO, temporary)
            copied = 0
            while True:
                check_deadline(site.name, deadline)
                chunk = source.read(min(CHUNK_BYTES, limit - copied + 1))
                if not chunk:
                    break
                copied += len(chunk)
                check_limit(site.name, "runtime.zip_bytes", copied, limit)
                count_work(site.name, content_bytes=len(chunk))
                if snapshot.write(chunk) != len(chunk):
                    raise OSError(f"{site.name}: short write to temporary runtime ZIP")
            _check_zip_identities(site, requested, snapshot, deadline, prefix)


def _check_zip_identities(site: Path, requested: frozenset[str], stream: BinaryIO, deadline: float, prefix: str) -> None:
    search_root = PurePosixPath(prefix or site.name)
    with open_zip_index(site.name, stream, NATIVE_WHEEL, deadline, allow_prefix=True) as archive:
        for member in archive.infolist():
            check_deadline(site.name, deadline)
            if not member.filename.startswith(prefix):
                continue
            root, sep, leaf = member.filename[len(prefix) :].partition("/")
            egg = root.upper() == "EGG-INFO" and search_root.suffix.lower() == ".egg"
            if not egg and not root.lower().endswith((".dist-info", ".egg-info")):
                continue
            stem = search_root.stem if egg else PurePosixPath(root).stem
            candidate = _normalized(stem.partition("-")[0])
            if candidate in requested:
                raise ValueError(f"{candidate}: installed provenance requires filesystem distribution metadata ({site.name}/{prefix}{root})")
            legacy = egg or root.lower().endswith(".egg-info")
            if member.is_dir() or not (leaf == "METADATA" or legacy and (leaf == "PKG-INFO" or not sep)):
                continue
            # BZIP2 has bounded decoder workspace and Python 3.15 caps its output per read.
            # Other ZIP codecs can request a decoder window independently of the output limit.
            if member.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2} or member.flag_bits & (1 | 32 | 64):
                raise ValueError(f"{site.name}: unsupported compression or encryption for ZIP identity metadata: {member.filename}")
            check_limit(site.name, "installed.compressed_metadata_bytes", member.compress_size, 2 * MIB)
            check_limit(site.name, "installed.metadata_bytes", member.file_size, MIB)
            with archive.open(member) as source:
                data = source.read(MIB + 1)
            check_deadline(site.name, deadline)
            check_limit(site.name, "installed.metadata_bytes", len(data), MIB)
            count_inventory(site.name, 0, len(data))
            headers = Parser().parsestr(data.decode("utf-8"), headersonly=True)
            for value in headers.get_all("Name", []):
                candidate = _normalized(value)
                if candidate in requested:
                    raise ValueError(f"{candidate}: installed provenance requires filesystem distribution metadata ({site.name}/{prefix}{root})")
    check_deadline(site.name, deadline)


def _runtime_distributions(requested: frozenset[str], search_path: Iterable[object]) -> Iterator[Distribution]:
    # The default importlib finder lists a whole directory or ZIP before yielding.
    # Use the same sys.path search roots with bounded discovery instead.
    for entry in search_path:
        if not isinstance(entry, (str, Path)):
            continue
        site = Path(entry)
        # zipimport also accepts archive.zip/subdirectory as a search root.
        for root in chain((site,), site.parents):
            count_work("runtime", entries=1)
            try:
                mode = root.stat().st_mode
            except FileNotFoundError, NotADirectoryError:
                continue
            if root == site and stat.S_ISDIR(mode):
                yield from _site_distributions((site,))
            elif stat.S_ISREG(mode):
                prefix = "" if root == site else site.relative_to(root).as_posix() + "/"
                _check_runtime_zip(root, requested, prefix)
            break
    # Keep contributions from trusted runtime finders visible to the same
    # identity and filesystem checks; an opaque provider cannot establish proof.
    # The optional backport registers an instance of its own MetadataPathFinder
    # over the same sys.path roots. The bounded scan above already covers them.
    backport_finder = getattr(modules.get("importlib_metadata"), "MetadataPathFinder", None)
    for finder in sys.meta_path:
        if type(finder) is backport_finder:
            continue
        discover = getattr(finder, "find_distributions", None)
        if finder is not PathFinder and discover is not None:
            for dist in discover(DistributionFinder.Context()):
                count_work("runtime", entries=1)
                if not isinstance(dist, Distribution):
                    raise ValueError("runtime: installed provenance requires filesystem distribution metadata")
                yield dist


@verification_budget()
def distribution_inventory(paths: tuple[Path, ...]) -> dict[str, DistributionSnapshot]:
    """Read each identity once per observation pass, rejecting all duplicates."""
    inventory = {}
    for dist in _site_distributions(paths):
        snapshot = DistributionSnapshot(dist)
        if snapshot.name in inventory:
            raise ValueError("dependency environment contains duplicate installed identities")
        inventory[snapshot.name] = snapshot
    return inventory


def _hashes(dist: DistributionSnapshot, *, limit: int | InstalledLimits = MAX_INSTALLED_BYTES, shared_files: frozenset[str] = frozenset()) -> dict[str, str]:
    """Hash installed distribution files under a total byte limit, excluding bytecode and generated wrappers outside site-packages."""
    if isinstance(limit, InstalledLimits):
        bounds = limit
    else:
        if type(limit) is not int or not 0 < limit <= MAX_NATIVE_BYTES:
            raise ValueError(f"{dist.name}: installed package byte limit must be positive and at most 512 MiB")
        bounds = InstalledLimits(MAX_INSTALLED_FILES, limit)
    base = dist.location
    names = set()
    roots = {dist.metadata_root}
    for path in dist.records:
        # Entry-point wrappers can live outside site-packages. They are generated
        # by the installer and are deliberately not publication evidence.
        if ".." in path.parts or path.suffix == ".pyc":
            continue
        names.add(str(path))
        check_limit(dist.name, "installed.files", len(names), bounds.files)
        if len(path.parts) > 1 and not path.parts[0].endswith(".dist-info"):
            roots.add(path.parts[0])

    visited = 0
    for root in sorted(roots):
        pending = [base / root]
        while pending:
            directory = pending.pop()
            if directory.is_symlink() or directory.is_junction():
                raise ValueError(
                    f"{dist.name}: published dependency proof does not support symlinked package directories: {directory.relative_to(base).as_posix()}"
                )
            with os.scandir(directory) as entries:
                for entry in entries:
                    count_work(dist.name, entries=1)
                    visited += 1
                    check_limit(dist.name, "installed.walk_entries", visited, 4 * bounds.files)
                    target = Path(entry.path)
                    if target.is_junction() or entry.is_symlink() and entry.is_dir():
                        raise ValueError(
                            f"{dist.name}: published dependency proof does not support symlinked package directories: {target.relative_to(base).as_posix()}"
                        )
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(target)
                    elif target.suffix != ".pyc":
                        relative = target.relative_to(base).as_posix()
                        if root == dist.metadata_root or relative not in shared_files:
                            names.add(relative)
                            check_limit(dist.name, "installed.files", len(names), bounds.files)
    result = {}
    remaining = bounds.content_bytes
    for name in sorted(names):
        count_work(dist.name, entries=1)
        digest = hashlib.sha256()
        target = base / name
        with _open_regular(target, f"{dist.name}: installed package requires a regular file: {name}") as stream:
            # read(n) can reserve n bytes even for a tiny file. Keep the buffer
            # independent of the package allowance, including for native wheels.
            while data := stream.read(min(CHUNK_BYTES, remaining + 1)):
                remaining -= len(data)
                if remaining < 0:
                    check_limit(dist.name, "installed.bytes", bounds.content_bytes - remaining, bounds.content_bytes)
                count_work(dist.name, content_bytes=len(data))
                digest.update(data)
        result[name] = digest.hexdigest()
    return result


def inspect_installation(
    name: str, *, paths: tuple[Path, ...] | None = None, limit: int | InstalledLimits = MAX_INSTALLED_BYTES, shared_files: frozenset[str] = frozenset()
) -> dict[str, object]:
    """Observe metadata and installed bytes without importing the selected package."""
    return inspect_selected_installations({name: limit}, paths=paths, shared_files=shared_files)[name]


@verification_budget()
def inspect_selected_installations(
    limits: Mapping[str, int | InstalledLimits], *, paths: tuple[Path, ...] | None = None, shared_files: frozenset[str] = frozenset()
) -> dict[str, dict[str, object]]:
    """Discover all selected identities together, then observe each package's live bytes."""
    requested = frozenset(_normalized(name) for name in limits)
    candidates = _runtime_distributions(requested, sys.path) if paths is None else _site_distributions(paths)
    matches: dict[str, list[Distribution]] = {name: [] for name in requested}
    for dist in candidates:
        directory = _metadata_path(dist)
        stem = directory.parent.stem if directory.name.upper() == "EGG-INFO" and directory.parent.suffix.lower() == ".egg" else directory.stem
        claims = {_normalized(stem.partition("-")[0])}
        try:
            headers = _metadata_headers(directory, discovery=True)
        except MetadataNotFound:
            if claims & requested:
                raise
            continue
        # Both the metadata directory and every Name header can claim an identity.
        claims.update(_normalized(value) for value in headers.get_all("Name", []))
        for identity in claims & requested:
            matches[identity].append(dist)
    result = {}
    for name, limit in limits.items():
        identity = _normalized(name)
        candidates_for_name = matches[identity]
        if len(candidates_for_name) != 1:
            raise ValueError(f"{name}: expected exactly one installed distribution, found {len(candidates_for_name)}")
        snapshot = DistributionSnapshot(candidates_for_name[0])
        if snapshot.name != identity:
            raise ValueError(f"{name}: installed metadata does not identify the requested package")
        observed = inspect_distribution(snapshot, limit=limit, shared_files=shared_files)
        observed["name"] = name
        result[name] = observed
    return result


def inspect_distribution(
    dist: DistributionSnapshot, *, limit: int | InstalledLimits = MAX_INSTALLED_BYTES, shared_files: frozenset[str] = frozenset()
) -> dict[str, object]:
    """Read live bytes using the parsed metadata owned by this observation pass."""
    # Direct sources are identified by PEP 610, never by their version label.
    hashes = {} if dist.direct_url is not None else _hashes(dist, limit=limit, shared_files=shared_files)
    return {
        "name": dist.name,
        "version": dist.version,
        "direct_url": dist.direct_url,
        "wheel": dist.wheel,
        "files": hashes,
        "location": str(dist.location),
        "metadata_root": dist.metadata_root,
    }
