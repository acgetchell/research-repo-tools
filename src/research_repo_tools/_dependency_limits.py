"""Resource policies for installed-distribution and authenticated wheel observations."""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

MIB = 1024**2
GIB = 1024**3
CHUNK_BYTES = MIB
ARCHIVE_SECONDS = 1800
MAX_RECORD_BYTES = 32 * MIB
MAX_RECORD_ROW_BYTES = 64 * 1024
MAX_PATH_BYTES = 4096
MAX_SITE_ENTRIES = 100_000
MAX_RECORD_ROWS = 200_000
MAX_WHEEL_TAGS = 4096
MAX_TOTAL_ENTRIES = 8_000_000
MAX_TOTAL_CONTENT = 128 * GIB
MAX_TOTAL_DOWNLOAD = 32 * GIB
MAX_TOTAL_RECORDS = 1_000_000
MAX_TOTAL_METADATA = 256 * MIB
MAX_INSTALLED_FILES = 10_000
MAX_INSTALLED_BYTES = 32 * MIB
# Existing ceiling for in-memory receipt and runtime-bundle callers.
MAX_BUFFERED_BYTES = 512 * MIB


def check_limit(package: str, resource: str, observed: int, limit: int) -> None:
    """Raise ValueError with the package and observed count when the inclusive limit is exceeded."""
    if observed > limit:
        raise ValueError(f"{package}: {resource} limit exceeded (observed={observed}, limit={limit})")


@dataclass(frozen=True, slots=True)
class WheelLimits:
    """Byte, entry-count and optional download-time ceilings for one wheel."""

    download_bytes: int
    expanded_bytes: int
    member_bytes: int
    entries: int
    directory_bytes: int
    download_seconds: int | None = None


NATIVE_WHEEL = WheelLimits(4 * GIB, 8 * GIB, 4 * GIB, 100_000, 64 * MIB, download_seconds=1800)


@dataclass(frozen=True, slots=True)
class InstalledLimits:
    """Maximum file count and total content bytes for an installed distribution."""

    files: int
    content_bytes: int

    def __post_init__(self) -> None:
        if any(type(value) is not int or value < 0 for value in (self.files, self.content_bytes)):
            raise ValueError("installed resource limits must be nonnegative integers")


NATIVE_INSTALLATION = InstalledLimits(100_000, 8 * GIB)
RECEIPT_INSTALLATION = InstalledLimits(MAX_INSTALLED_FILES, MAX_BUFFERED_BYTES)


def buffered_limits(limit: int) -> WheelLimits:
    """Derive archive limits for a caller that holds at most limit bytes in memory."""
    if type(limit) is not int or not 0 < limit <= MAX_BUFFERED_BYTES:
        raise ValueError("dependency wheel exceeds its bounded byte limit")
    return WheelLimits(limit, limit, limit, MAX_INSTALLED_FILES, min(limit, 16 * MIB))


@dataclass(slots=True)
class _Totals:
    entries: int = 0
    content_bytes: int = 0
    downloaded: int = 0
    records: int = 0
    metadata_bytes: int = 0


_totals: ContextVar[_Totals | None] = ContextVar("wheel_verification_totals", default=None)


@contextmanager
def verification_budget() -> Generator[None]:
    """Share aggregate bounds across nested checks, resetting them for a fresh run."""
    if _totals.get() is not None:
        yield
        return
    token = _totals.set(_Totals())
    try:
        yield
    finally:
        _totals.reset(token)


def count_work(package: str, *, entries: int = 0, content_bytes: int = 0) -> None:
    """Charge each installed read or authenticated member to the active verification pass."""
    totals = _totals.get()
    if totals is not None:
        totals.entries += entries
        totals.content_bytes += content_bytes
        check_limit(package, "verification.entries", totals.entries, MAX_TOTAL_ENTRIES)
        check_limit(package, "verification.content_bytes", totals.content_bytes, MAX_TOTAL_CONTENT)


def count_download(package: str, size: int) -> None:
    """Charge received bytes, including retries, against the active verification budget."""
    totals = _totals.get()
    if totals is not None:
        totals.downloaded += size
        check_limit(package, "verification.download_bytes", totals.downloaded, MAX_TOTAL_DOWNLOAD)


def count_inventory(package: str, records: int, metadata_bytes: int) -> None:
    """Charge metadata bytes and record counts against the active verification budget."""
    totals = _totals.get()
    if totals is not None:
        totals.records += records
        totals.metadata_bytes += metadata_bytes
        check_limit(package, "verification.inventory_entries", totals.records, MAX_TOTAL_RECORDS)
        check_limit(package, "verification.metadata_bytes", totals.metadata_bytes, MAX_TOTAL_METADATA)
