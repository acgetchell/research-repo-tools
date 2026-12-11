"""Bound a wheel's ZIP index before ZipFile allocates it (PKWARE APPNOTE 4.3)."""

import copy
import hashlib
import os
import stat
import struct
import time
import zipfile
import zlib
from collections.abc import Generator
from contextlib import contextmanager
from typing import BinaryIO

from research_repo_tools._dependency_limits import ARCHIVE_SECONDS, CHUNK_BYTES, MAX_PATH_BYTES, WheelLimits, check_limit, count_work

_END = struct.Struct("<4s4H2IH")
_LOCATOR = struct.Struct("<4sIQI")
_END64 = struct.Struct("<4sQ2H2I4Q")
# The three variable-length fields and starting disk in a central file header.
_HEADER = struct.Struct("<4s24x4H10x")


def check_deadline(package: str, deadline: float) -> None:
    """Raise ValueError when the monotonic clock reaches the verification deadline."""
    if time.monotonic() >= deadline:
        raise ValueError(f"{package}: wheel verification exceeded {ARCHIVE_SECONDS} seconds")


def read_zip_end(package: str, stream: BinaryIO, size: int) -> tuple[int, bytes] | None:
    """Locate the bounded classic end record without suppressing errors from the descriptor."""
    tail_size = min(size, 65535 + _END.size)
    stream.seek(size - tail_size)
    tail = stream.read(tail_size)
    if len(tail) != tail_size:
        raise ValueError(f"{package}: truncated ZIP tail")
    # Match ZipFile's no-comment fast path even when a size/offset contains
    # the four signature bytes. Both readers must select the same directory.
    if tail[-_END.size :].startswith(b"PK\x05\x06") and tail.endswith(b"\x00\x00"):
        offset = len(tail) - _END.size
    else:
        offset = tail.rfind(b"PK\x05\x06")
    if offset < 0 or len(tail) - offset < _END.size:
        return None
    return size - tail_size + offset, tail[offset:]


def preflight(package: str, stream: BinaryIO, limits: WheelLimits, deadline: float, *, allow_prefix: bool = False) -> None:
    """Bound the ZIP central directory before constructing its in-memory index.

    allow_prefix permits an embedded archive such as a launcher payload. The
    caller supplies a seekable binary stream and an absolute monotonic deadline.
    """
    check_deadline(package, deadline)
    size = stream.seek(0, os.SEEK_END)
    check_limit(package, "wheel.download_bytes", size, limits.download_bytes)
    record = read_zip_end(package, stream, size)
    if record is None:
        raise ValueError(f"{package}: missing ZIP end record")
    end, tail = record
    _, disk, start_disk, local, entries, length, start, comment = _END.unpack_from(tail)
    # A launcher can embed its ZIP as an executable resource followed by other bytes.
    # Keep the end of a published wheel exact and require the full comment in both modes.
    comment_end = _END.size + comment
    if disk or start_disk or comment_end > len(tail) or (not allow_prefix and comment_end != len(tail)):
        raise ValueError(f"{package}: invalid or multidisk ZIP end record")
    if end >= _LOCATOR.size:
        stream.seek(end - _LOCATOR.size)
        locator = stream.read(_LOCATOR.size)
        if len(locator) != _LOCATOR.size:
            raise ValueError(f"{package}: truncated ZIP64 locator")
        magic, disk64, position, disks = _LOCATOR.unpack(locator)
        if magic == b"PK\x06\x07":
            if disk64 or disks != 1 or position + _END64.size > end - _LOCATOR.size:
                raise ValueError(f"{package}: invalid ZIP64 locator")
            physical = position
            stream.seek(physical)
            record = stream.read(_END64.size)
            if len(record) == _END64.size and allow_prefix and not record.startswith(b"PK\x06\x06"):
                # CPython accepts a prepended launcher with a fixed-size ZIP64 end record.
                physical = end - _LOCATOR.size - _END64.size
                stream.seek(physical)
                record = stream.read(_END64.size)
            if len(record) != _END64.size:
                raise ValueError(f"{package}: truncated ZIP64 end record")
            magic, record_size, _, _, disk, start_disk, local64, entries64, length64, start64 = _END64.unpack(record)
            if magic != b"PK\x06\x06" or disk or start_disk or physical + 12 + record_size != end - _LOCATOR.size or start64 + length64 != position:
                raise ValueError(f"{package}: invalid ZIP64 end record")
            if any(
                old not in (actual, sentinel)
                for old, actual, sentinel in (
                    (local, local64, 0xFFFF),
                    (entries, entries64, 0xFFFF),
                    (length, length64, 0xFFFFFFFF),
                    (start, start64, 0xFFFFFFFF),
                )
            ):
                raise ValueError(f"{package}: inconsistent ZIP64 directory")
            local, entries, length, start, end = local64, entries64, length64, start64, physical
    # Runtime ZIP applications can have a launcher before ZIP-relative offsets.
    prefix = end - length - start
    if local != entries or prefix < 0 or (prefix and not allow_prefix):
        raise ValueError(f"{package}: inconsistent ZIP central directory")
    check_limit(package, "wheel.central_directory_bytes", length, limits.directory_bytes)
    check_limit(package, "wheel.entries", entries, limits.entries)
    count_work(package, entries=entries)
    stream.seek(start + prefix)
    count = 0
    while stream.tell() < end:
        check_deadline(package, deadline)
        header = stream.read(_HEADER.size)
        if len(header) != _HEADER.size:
            raise ValueError(f"{package}: truncated ZIP central header")
        magic, name, extra, comment, disk = _HEADER.unpack(header)
        if magic != b"PK\x01\x02" or disk or not name or stream.tell() + name + extra + comment > end:
            raise ValueError(f"{package}: invalid ZIP central header")
        check_limit(package, "wheel.path_bytes", name, MAX_PATH_BYTES)
        stream.seek(name + extra + comment, os.SEEK_CUR)
        count += 1
        check_limit(package, "wheel.entries", count, limits.entries)
    if count != entries:
        raise ValueError(f"{package}: ZIP central directory entry count differs")


@contextmanager
def open_zip_index(package: str, stream: BinaryIO, limits: WheelLimits, deadline: float, *, allow_prefix: bool = False) -> Generator[zipfile.ZipFile]:
    """Open a bounded ZIP index on the same file descriptor that passed preflight."""
    preflight(package, stream, limits, deadline, allow_prefix=allow_prefix)
    check_deadline(package, deadline)
    try:
        with zipfile.ZipFile(stream) as archive:
            yield archive
    except (zipfile.BadZipFile, EOFError, NotImplementedError, zlib.error) as error:
        raise ValueError(f"{package}: invalid or unsupported wheel archive: {error}") from error


@contextmanager
def open_wheel(package: str, stream: BinaryIO, limits: WheelLimits, *, deadline: float | None = None) -> Generator[zipfile.ZipFile]:
    """Yield a checked wheel index and close the archive on exit. The stream belongs to the caller."""
    if deadline is None:
        deadline = time.monotonic() + ARCHIVE_SECONDS
    with open_zip_index(package, stream, limits, deadline) as archive:
        members = archive.infolist()
        check_limit(package, "wheel.expanded_bytes", sum(member.file_size for member in members), limits.expanded_bytes)
        offsets = set()
        prefix_bytes = 0
        for member in members:
            check_deadline(package, deadline)
            if member.filename != member.orig_filename:
                raise ValueError(f"{package}: ambiguous archive path")
            # ArchivePaths retains distinct ancestor spellings. Charge a conservative
            # upper bound on their UTF-8 lengths before constructing those indexes.
            prefix_bytes += len(member.filename.encode("utf-8")) * (member.filename.count("/") + 1)
            check_limit(package, "wheel.path_prefix_bytes", prefix_bytes, 4 * limits.directory_bytes)
            check_limit(package, "wheel.member_bytes", member.file_size, limits.member_bytes)
            if member.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED} or member.flag_bits & (1 | 32 | 64):
                raise ValueError(f"{package}: unsupported wheel compression or encryption")
            kind = stat.S_IFMT(member.external_attr >> 16)
            if kind == stat.S_IFLNK:
                raise ValueError("dependency wheels cannot contain symlinks")
            if kind not in (0, stat.S_IFDIR if member.is_dir() else stat.S_IFREG):
                raise ValueError(f"{package}: wheel member has an unsupported file type")
            if member.header_offset in offsets or member.is_dir() and member.file_size:
                raise ValueError(f"{package}: overlapping wheel members or nonempty directory")
            offsets.add(member.header_offset)
        yield archive


def member_digest(package: str, archive: zipfile.ZipFile, member: zipfile.ZipInfo, limits: WheelLimits, expanded_before: int, deadline: float) -> str:
    """Hash the full decompressed member, checking its declared size, CRC, byte budget and deadline."""
    digest = hashlib.sha256()
    count = 0
    # ZipExtFile stops at the claimed size. Probe one byte further so a short
    # declaration cannot authenticate only a prefix. Read through the CRC check.
    probe = copy.copy(member)
    probe.file_size += 1
    check_deadline(package, deadline)
    with archive.open(probe) as source:
        while True:
            chunk = source.read(min(CHUNK_BYTES, member.file_size - count + 1))
            check_deadline(package, deadline)
            if not chunk:
                break
            count += len(chunk)
            check_limit(package, "wheel.expanded_bytes", expanded_before + count, limits.expanded_bytes)
            check_limit(package, "wheel.member_bytes", count, limits.member_bytes)
            if count > member.file_size:
                raise ValueError(f"{package}: expanded wheel member differs from its declared size")
            digest.update(chunk)
    if count != member.file_size:
        raise ValueError(f"{package}: expanded wheel member differs from its declared size")
    return digest.hexdigest()
