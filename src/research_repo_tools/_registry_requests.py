"""Read exact registry URLs with bounded responses and public-registry retry budgets."""

import hashlib
import http.client
import io
import math
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from email.message import Message
from email.utils import parsedate_to_datetime
from queue import Empty, Queue
from typing import TYPE_CHECKING, BinaryIO, cast, override
from urllib.parse import SplitResult, urlsplit

from research_repo_tools._dependency_limits import check_limit, count_download
from research_repo_tools._http import HTTPSRedirect, close_http_error, closing_http_errors
from research_repo_tools._parsed_values import positive_integer
from research_repo_tools.dependency_progress import report

if TYPE_CHECKING:
    from research_repo_tools.dependency_build_policy import ExternalBuildInput


_LOCK = threading.Lock()
_requested_at: float | None = None
_TRANSIENT = frozenset({408, 429, 500, 502, 503, 504})
_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org", "crates.io", "static.crates.io"})
_TIMEOUT_ENV = "RRT_REGISTRY_TIMEOUT_SECONDS"
_CONNECT_TIMEOUT = 30.0
_READ_TIMEOUT = 30.0
_DNS_SLOTS = threading.BoundedSemaphore(4)
_CHUNK_SIZE = 64 * 1024
_remaining: ContextVar[Callable[[], float] | None] = ContextVar("registry_deadline", default=None)


class RegistryLookupError(ValueError):
    """Registry evidence is unavailable or malformed, rather than absent."""

    # Keep the documented exception path in tracebacks and pickles.
    __module__ = "research_repo_tools.registry"


class TransientRegistryError(RegistryLookupError):
    """A transient registry GET failure exhausted the bounded retry policy."""

    __module__ = "research_repo_tools.registry"


def registry_timeout() -> int:
    """Read the total per-GET budget, in whole seconds, including retries."""
    value = os.environ.get(_TIMEOUT_ENV, "60")
    if not (value.isascii() and value.isdecimal() and len(value) <= 3 and 1 <= int(value) <= 900):
        raise ValueError(f"{_TIMEOUT_ENV} must be a whole number of seconds from 1 to 900 (default 60)")
    return int(value)


def _identity(parsed: SplitResult) -> str:
    path = parsed.path.strip("/").split("/")
    if parsed.netloc == "pypi.org" and path[:1] == ["pypi"] and path[-1:] == ["json"]:
        path = path[1:-1]
    elif parsed.netloc == "crates.io" and path[:3] == ["api", "v1", "crates"]:
        path = path[3:]
    else:
        path = path[-1:]
    return f"{parsed.netloc} {'/'.join(path)}".rstrip()


class _BudgetExpired(TimeoutError):
    pass


class _StalledRead(TimeoutError):
    pass


def _io_timeout(remaining: Callable[[], float], cap: float) -> float:
    seconds = remaining()
    if seconds <= 0:
        raise _BudgetExpired
    return min(cap, seconds)


type _AddressInfo = tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes]]


def _resolve_addresses(address: tuple[str, int], cap: float, remaining: Callable[[], float]) -> Sequence[_AddressInfo]:
    """Resolve addresses within the caller's budget using a bounded DNS worker slot.

    Native DNS can outlive a timed-out caller. The worker releases its slot when it exits.
    """
    if not _DNS_SLOTS.acquire(timeout=_io_timeout(remaining, cap)):
        _io_timeout(remaining, cap)
        raise TimeoutError("registry DNS resolver slots are busy")
    # Queue.get rechecks its monotonic deadline if the native wait wakes early.
    result: Queue[Sequence[_AddressInfo] | BaseException] = Queue()
    ownership = threading.Lock()
    claimed = False

    def claim() -> bool:
        nonlocal claimed
        with ownership:
            if claimed:
                return False
            claimed = True
            return True

    def resolve() -> None:
        if not claim():
            return
        try:
            result.put(socket.getaddrinfo(*address, 0, socket.SOCK_STREAM))
        except BaseException as error:
            result.put(error)
        finally:
            _DNS_SLOTS.release()

    try:
        _io_timeout(remaining, cap)
        threading.Thread(target=resolve, daemon=True).start()
    except BaseException:
        if claim():
            _DNS_SLOTS.release()
        raise
    try:
        observed = result.get(timeout=_io_timeout(remaining, cap))
    except Empty:
        _io_timeout(remaining, cap)
        raise TimeoutError("registry DNS lookup timed out") from None
    _io_timeout(remaining, cap)
    if isinstance(observed, BaseException):
        raise observed
    return observed


def _connect_tcp(address: tuple[str, int], cap: float, source_address: tuple[str, int] | None, *, remaining: Callable[[], float]) -> socket.socket:
    """Try resolved TCP addresses in order within the budget and return the connected socket.

    Close failed sockets and give ownership of the connected socket to the caller.
    """
    last_error: OSError = OSError("registry DNS lookup returned no TCP addresses")
    for family, kind, protocol, _, endpoint in _resolve_addresses(address, cap, remaining):
        timeout = _io_timeout(remaining, cap)
        sock = None
        try:
            sock = socket.socket(family, kind, protocol)
            sock.settimeout(timeout)
            if source_address is not None:
                sock.bind(source_address)
            sock.connect(endpoint)
            sock.settimeout(_io_timeout(remaining, cap))
            return sock
        except BaseException as error:
            if sock is not None:
                sock.close()
            if not isinstance(error, OSError) or isinstance(error, _BudgetExpired):
                raise
            last_error = error
    raise last_error


class _DeadlineReader(io.RawIOBase):
    """Apply the remaining budget to each socket read, including HTTP framing."""

    def __init__(self, stream: io.RawIOBase, sock: socket.socket, remaining: Callable[[], float]):
        self._stream = stream
        self._socket = sock
        self._remaining = remaining

    @override
    def readable(self) -> bool:
        return True

    @override
    def readinto(self, buffer) -> int | None:
        self._socket.settimeout(_io_timeout(self._remaining, _READ_TIMEOUT))
        return cast("int | None", self._stream.readinto(buffer))

    @override
    def close(self) -> None:
        try:
            self._stream.close()
        finally:
            super().close()


class RegistryHTTPSHandler(urllib.request.HTTPSHandler):
    """Keep urllib TLS, proxy and redirect behavior while budgeting socket reads."""

    @override
    def do_open(self, http_class: Callable[..., http.client.HTTPConnection], req: urllib.request.Request, **http_conn_args):
        """Apply the active registry budget to HTTPS connections and response reads."""
        remaining = _remaining.get()
        if remaining is None:
            return super().do_open(http_class, req, **http_conn_args)

        class Response(http.client.HTTPResponse):
            def __init__(self, sock: socket.socket, *args, **kwargs):
                super().__init__(sock, *args, **kwargs)
                stream = self.fp
                assert stream is not None  # HTTPResponse initializes this from the connected socket.
                self.fp = io.BufferedReader(_DeadlineReader(stream.detach(), sock, remaining))

        def connection(host, timeout=None, **kwargs) -> http.client.HTTPConnection:
            cap = _CONNECT_TIMEOUT if timeout is None else timeout
            connected = http_class(host, timeout=_io_timeout(remaining, cap), **kwargs)
            connected.response_class = Response
            native_tunnel = cast("Callable[[], None]", getattr(connected, "_tunnel"))
            native_connect = connected.connect

            def connect(address, timeout, source_address):
                return _connect_tcp(address, timeout, source_address, remaining=remaining)

            def refresh_timeout() -> None:
                sock = connected.sock
                assert sock is not None  # Successful native connection steps leave the socket open.
                sock.settimeout(_io_timeout(remaining, cap))

            def tunnel() -> None:
                native_tunnel()
                refresh_timeout()

            def connect_for_request() -> None:
                native_connect()
                refresh_timeout()

            setattr(connected, "_create_connection", connect)
            setattr(connected, "_tunnel", tunnel)
            setattr(connected, "connect", connect_for_request)
            return connected

        return super().do_open(connection, req, **http_conn_args)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject redirects before any request is made to a second endpoint."""

    @override
    def http_error_302(self, req, fp, code, msg, headers) -> None:
        """Hand the original response to the caller's HTTP error cleanup before parsing Location."""
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


_OPENER = urllib.request.build_opener(RegistryHTTPSHandler(), _NoRedirectHandler())


def read_custom_index(url: str, *, limit: int, metadata: bool, metadata_accept: str = "application/json") -> bytes:
    """Read up to limit + 1 bytes once from a configured metadata or distribution URL.

    The caller checks the returned size against the metadata limit or the declared
    artifact size. Preserve HTTP errors so only an exact metadata 404 proves absence.
    """
    request: str | urllib.request.Request = url
    if metadata:
        request = urllib.request.Request(
            url, headers={"Accept": metadata_accept, "User-Agent": "research-repo-tools (https://github.com/acgetchell/research-repo-tools)"}
        )
    subject = "registry" if metadata else "published distribution"
    try:
        with closing_http_errors(), _OPENER.open(request, timeout=15 if metadata else 30) as response:
            if response.status != 200 or response.url != url:
                raise RegistryLookupError(f"{subject} returned an unexpected status or redirect")
            payload = cast(http.client.HTTPResponse, response).read(limit + 1)
            if len(payload) <= limit and (missing := getattr(response, "length", None)):
                raise http.client.IncompleteRead(b"", missing)
            return payload
    except http.client.IncompleteRead as error:
        raise TransientRegistryError(f"configured-index {subject} response was truncated; retry verification") from error


def _retry_after(value: str | None) -> float:
    if value is None:
        return 0.0
    try:
        delay = float(value) if value.isascii() and value.isdecimal() else (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
    except ValueError, TypeError, OverflowError:
        raise ValueError("registry Retry-After is invalid; stop and retry later") from None
    if not math.isfinite(delay) or delay > 10:
        raise ValueError("registry Retry-After exceeds the ten-second retry bound; retry later")
    return max(0.0, delay)


def _open(
    opener: urllib.request.OpenerDirector, request: str | urllib.request.Request, timeout: float, remaining: Callable[[], float]
) -> http.client.HTTPResponse:
    token = _remaining.set(remaining)
    try:
        return cast(http.client.HTTPResponse, opener.open(request, timeout=timeout))
    finally:
        _remaining.reset(token)


@contextmanager
def _response(
    url: str, timeout: float, remaining: Callable[[], float], *, accept: str = "application/json", resume: tuple[int, str] | None = None
) -> Generator[http.client.HTTPResponse]:
    headers = {"Accept": accept, "Accept-Encoding": "identity", "User-Agent": "research-repo-tools"}
    if resume is not None:
        offset, validator = resume
        headers.update({"Range": f"bytes={offset}-", "If-Range": validator})
    request = urllib.request.Request(url, headers=headers)
    with _open(_OPENER, request, timeout, remaining) as response:
        if response.url != url or not (response.status == 200 or resume is not None and response.status == 206):
            raise ValueError("registry returned an unexpected status or redirect")
        yield response


def _chunks(response: http.client.HTTPResponse, limit: int, remaining: Callable[[], float]) -> Iterator[bytes]:
    received = 0
    while True:
        if remaining() <= 0:
            raise _BudgetExpired
        try:
            chunk = response.read1(min(_CHUNK_SIZE, limit + 1 - received))
        except TimeoutError:
            if remaining() <= 0:
                raise _BudgetExpired from None
            raise _StalledRead from None
        if remaining() <= 0:
            raise _BudgetExpired
        if not isinstance(chunk, bytes):
            raise ValueError("registry response exceeds its byte limit or is not bytes")
        if not chunk:
            if missing := getattr(response, "length", None):
                raise http.client.IncompleteRead(b"", missing)
            return
        received += len(chunk)
        yield chunk


def _read_body(response: http.client.HTTPResponse, limit: int, remaining: Callable[[], float]) -> bytes:
    payload = bytearray()
    for chunk in _chunks(response, limit, remaining):
        if len(payload) + len(chunk) > limit:
            raise ValueError("registry response exceeds its byte limit or is not bytes")
        payload.extend(chunk)
    return bytes(payload)


def _request(url: str, timeout: float, limit: int, *, remaining: Callable[[], float]) -> bytes:
    with _response(url, timeout, remaining) as response:
        return _read_body(response, limit, remaining)


def _wheel_header(response: http.client.HTTPResponse, key: str, package: str) -> str | None:
    headers = getattr(response, "headers", {})
    if isinstance(headers, Message) and len(headers.get_all(key, [])) > 1:
        raise ValueError(f"{package}: ambiguous wheel {key}")
    value = headers.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{package}: invalid wheel {key}")
    return cast(str, value).strip(" \t")


class _RangeUnavailable(Exception):
    """A refused range leaves one full GET eligible within the original attempt budget."""


class _WheelDownload:
    """One private spool, its running digest and the validator for any retained prefix."""

    def __init__(self, package: str, destination: BinaryIO, size: int | None, limit: int):
        self.package = package
        self.destination = destination
        self.size = size
        self.limit = limit
        self.total = size
        self.received = 0
        self.hashed = hashlib.sha256()
        self.etag: str | None = None

    def resume(self) -> tuple[int, str] | None:
        """Return the byte offset and strong ETag for a resumable prefix, or None to start over."""
        upper = self.limit if self.total is None else self.total
        if self.etag is not None and 0 < self.received < upper:
            return self.received, self.etag
        return None

    def receive(self, response: http.client.HTTPResponse, remaining: Callable[[], float]) -> None:
        """Append a matching partial response or reset the spool and digest for a full response."""
        package = self.package
        mismatch = f"{package}: published dependency wheel bytes differ from the lock"
        length = _wheel_header(response, "Content-Length", package)
        declared = None
        if length is not None:
            if not length.isascii() or not length.isdecimal() or len(length) > 20:
                raise ValueError(f"{package}: invalid wheel Content-Length")
            declared = int(length)
            check_limit(package, "wheel.download_bytes", declared, self.limit)
        extent = _wheel_header(response, "Content-Range", package)
        etag = _wheel_header(response, "ETag", package)
        encoding = _wheel_header(response, "Content-Encoding", package)
        if encoding not in (None, "") and encoding.lower() != "identity":
            raise ValueError(f"{package}: encoded wheel response does not represent the requested identity bytes")
        if response.status == 206:
            match = re.fullmatch(r"bytes ([0-9]{1,20})-([0-9]{1,20})/([0-9]{1,20})", extent or "", re.IGNORECASE | re.ASCII)
            if match is None:
                raise ValueError(f"{package}: invalid wheel Content-Range")
            start, end, total = map(int, match.groups())
            check_limit(package, "wheel.download_bytes", total, self.limit)
            if (
                start != self.received
                or (self.total is not None and total != self.total)
                or not start <= end < total
                or (etag is not None and etag != self.etag)
            ):
                raise ValueError(f"{package}: resumed wheel range or validator differs from the requested representation")
            self.total = total
            span = end - start + 1
            if declared is not None and declared != span:
                raise ValueError(f"{package}: wheel Content-Length differs from its Content-Range")
            declared = span
        else:
            if extent is not None:
                raise ValueError(f"{package}: unexpected wheel Content-Range on a full response")
            if self.size is not None and declared is not None and declared != self.size:
                raise ValueError(f"{mismatch} (Content-Length={declared}, expected={self.size})")
            self.total = self.size if self.size is not None else declared
            ranges = _wheel_header(response, "Accept-Ranges", package)
            self.etag = etag if (ranges or "").lower() != "none" and re.fullmatch(r'"[\x21\x23-\x7e\x80-\xff]*"', etag or "") else None
            try:
                self.destination.seek(0)
                self.destination.truncate()
            except OSError as error:
                raise ValueError(f"{package}: temporary wheel storage could not be reset: {error}") from error
            self.received = 0
            self.hashed = hashlib.sha256()

        offset = self.received
        bound = self.limit if self.total is None else self.total
        if declared is not None:
            bound = min(bound, offset + declared)
        # read1 returns payload bytes. An incomplete chunk delimiter is only HTTP framing.
        for chunk in _chunks(response, bound - offset, remaining):
            self.received += len(chunk)
            count_download(package, len(chunk))
            check_limit(package, "wheel.download_bytes", self.received, self.limit)
            if self.received > bound:
                raise ValueError(f"{mismatch} (received={self.received}, expected at most {bound})")
            try:
                if self.destination.write(chunk) != len(chunk):
                    raise OSError("short write")
            except OSError as error:
                raise ValueError(f"{package}: temporary wheel storage failed at {self.received} bytes: {error}") from error
            self.hashed.update(chunk)
        if declared is not None and self.received - offset != declared:
            raise http.client.IncompleteRead(b"", declared - (self.received - offset))
        if response.status == 206 and self.total is not None and self.received < self.total:
            raise http.client.IncompleteRead(b"", self.total - self.received)
        if self.size is not None and self.received != self.size:
            raise ValueError(f"{mismatch} (received={self.received}, expected={self.size})")


def download_wheel(
    url: str, destination: BinaryIO, *, package: str, size: int | None, digest: str, limit: int, custom_index: bool, timeout_seconds: int | None = None
) -> None:
    """Authenticate a complete wheel, resuming bounded public GETs within this invocation."""
    if size is not None:
        check_limit(package, "wheel.download_bytes", size, limit)
    budget = registry_timeout() if timeout_seconds is None else timeout_seconds
    transfer = _WheelDownload(package, destination, size, limit)

    def attempt(timeout: float, remaining: Callable[[], float]) -> None:
        resume = None if custom_index else transfer.resume()
        try:
            with _response(url, timeout, remaining, accept="*/*", resume=resume) as response:
                transfer.receive(response, remaining)
        except urllib.error.HTTPError as error:
            if resume is None or error.url != url or error.code != 416:
                raise
            close_http_error(error)
            transfer.etag = None
            raise _RangeUnavailable from None
        if transfer.hashed.hexdigest() != digest:
            raise ValueError(f"{package}: published dependency wheel bytes differ from the lock (SHA-256)")
        try:
            destination.flush()
            destination.seek(0)
        except OSError as error:
            raise ValueError(f"{package}: temporary wheel storage failed at {transfer.received} bytes: {error}") from error
        if remaining() <= 0:
            raise _BudgetExpired

    if custom_index:
        deadline = time.monotonic() + budget
        try:
            with closing_http_errors():
                attempt(min(_CONNECT_TIMEOUT, budget), lambda: deadline - time.monotonic())
        except http.client.IncompleteRead as error:
            raise TransientRegistryError(
                f"{package}: configured-index wheel download was truncated at {transfer.received} bytes; retry verification"
            ) from error
        except (TimeoutError, urllib.error.URLError) as error:
            if isinstance(error, urllib.error.URLError) and not isinstance(error.reason, TimeoutError):
                raise
            raise TransientRegistryError(f"{package}: wheel download timed out (total budget={budget}s, stalled read={_READ_TIMEOUT:g}s)") from error
    else:
        try:
            _public_get(url, attempt, clock=time.monotonic, sleep=time.sleep, budget=budget)
        except TransientRegistryError as error:
            raise TransientRegistryError(f"{package}: {error} (wheel bytes received={transfer.received}, expected={transfer.total})") from error


class _ReleaseRedirect(HTTPSRedirect):
    @override
    def validate(self, url: str) -> None:
        super().validate(url)
        if urlsplit(url).netloc not in {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}:
            raise ValueError("external build input redirected outside GitHub release storage")


def read_release_asset(asset: ExternalBuildInput, *, limit: int) -> bytes:
    """Restart each GET at the pinned release URL, never a signed redirect or partial download."""
    budget = registry_timeout()
    print(f"Downloading GitHub release asset for {asset.package} ({asset.platform}, {budget}s budget)", file=sys.stderr, flush=True)

    def attempt(timeout: float, remaining: Callable[[], float]) -> bytes:
        redirect = _ReleaseRedirect()
        opener = urllib.request.build_opener(RegistryHTTPSHandler(), redirect)
        with _open(opener, asset.url, timeout, remaining) as response:
            if response.url != asset.url:
                redirect.validate(response.url)
            if response.status != 200:
                raise ValueError(f"unexpected HTTP {response.status}")
            return _read_body(response, limit, remaining)

    try:
        return _retry_get(asset.url, attempt, clock=time.monotonic, sleep=time.sleep, budget=budget, github_package=asset.package)
    except http.client.HTTPException:
        raise ValueError(f"GitHub release asset for {asset.package}: invalid HTTP response") from None


def read_registry(
    url: str,
    *,
    limit: int,
    transport: Callable[[str, float, int], bytes] | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> bytes:
    """At most three attempts within the configured total GET budget.

    Preserve the exact URL and response limits on every attempt. Every crates.io
    API attempt participates in process-wide one-second pacing. No observation
    survives this call. Integrity/parse errors are never transient failures.
    """
    clock = clock if clock is not None else time.monotonic
    sleep = sleep if sleep is not None else time.sleep
    positive_integer(limit, "registry response byte limit")

    def attempt(timeout: float, remaining: Callable[[], float]) -> bytes:
        payload = _request(url, timeout, limit, remaining=remaining) if transport is None else transport(url, timeout, limit)
        if not isinstance(payload, bytes) or len(payload) > limit:
            raise ValueError("registry response exceeds its byte limit or is not bytes")
        return payload

    return _public_get(url, attempt, clock=clock, sleep=sleep, budget=registry_timeout())


def _public_get[T](
    url: str, attempt_get: Callable[[float, Callable[[], float]], T], *, clock: Callable[[], float], sleep: Callable[[float], None], budget: int
) -> T:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc not in _HOSTS or parsed.query or parsed.fragment or "\\" in url or any(c.isspace() for c in url):
        raise ValueError("dependency registry URL must use an exact supported public HTTPS origin without credentials or query")
    return _retry_get(url, attempt_get, clock=clock, sleep=sleep, budget=budget)


def _retry_get[T](
    url: str,
    attempt_get: Callable[[float, Callable[[], float]], T],
    *,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    budget: int,
    github_package: str | None = None,
) -> T:
    parsed = urlsplit(url)
    identity = f"GitHub release asset for {github_package}" if github_package is not None else f"registry GET {_identity(parsed)}"
    deadline = clock() + budget

    def remaining() -> float:
        return deadline - clock()

    def request() -> T:
        timeout = _io_timeout(remaining, _CONNECT_TIMEOUT)
        result = attempt_get(timeout, remaining)
        if remaining() <= 0:
            raise _BudgetExpired
        return result

    last_failure = "connection timeout or failure"
    for attempt in range(3):
        delay = float(2**attempt)
        # Observer failures belong to the caller, never to transport retries.
        # Report before taking the pacing lock; request() includes callback and
        # pacing time in the remaining I/O budget.
        report("request", "registry", detail=parsed.netloc)
        try:
            if parsed.netloc == "crates.io" and parsed.path.startswith("/api/"):
                global _requested_at
                seconds = remaining()
                if seconds <= 0 or not _LOCK.acquire(timeout=seconds):
                    raise _BudgetExpired
                try:
                    if _requested_at is not None:
                        wait = max(0.0, 1.0 - (clock() - _requested_at))
                        if wait >= remaining():
                            raise _BudgetExpired
                        if wait:
                            sleep(wait)
                    _requested_at = clock()
                    return request()
                finally:
                    _LOCK.release()
            return request()
        except urllib.error.HTTPError as error:
            close_http_error(error)
            if remaining() <= 0:
                last_failure = "total download budget exhausted"
                break
            if github_package is not None:
                if error.url != url:
                    _ReleaseRedirect().validate(error.url)
                if error.code not in _TRANSIENT:
                    raise ValueError(f"{identity}: HTTP {error.code}") from None
            elif error.url != url or error.code not in _TRANSIENT:
                raise
            last_failure = f"HTTP {error.code}"
            try:
                delay = max(delay, _retry_after(error.headers.get("Retry-After")))
            except ValueError as retry_error:
                raise ValueError(f"{identity}: {retry_error}") from None
        except _BudgetExpired:
            last_failure = "total download budget exhausted"
            break
        except _StalledRead:
            last_failure = "stalled body read"
        except http.client.IncompleteRead:
            last_failure = "truncated response body"
        except _RangeUnavailable:
            last_failure = "range refused; a full response is needed"
        except OSError as error:
            reason = error.reason if isinstance(error, urllib.error.URLError) else error
            if isinstance(reason, socket.gaierror) and reason.errno == socket.EAI_AGAIN:
                last_failure = "temporary DNS lookup failure"
            elif isinstance(reason, (TimeoutError, ConnectionError)):
                last_failure = "total download budget exhausted" if remaining() <= 0 else "connection or response-header timeout/failure"
            else:
                raise ValueError(f"{identity} failed; availability is unproven") from None
        except ValueError as error:
            raise ValueError(f"{identity}: {error}") from None
        if attempt == 2 or delay >= remaining():
            break
        retry = f"attempt {attempt + 2}/3 after {delay:g}s"
        if github_package is not None:
            print(f"{identity}: {last_failure}, {retry}", file=sys.stderr, flush=True)
        report("retry", "registry", detail=f"{parsed.netloc}; {retry}")
        if delay >= remaining():
            break
        sleep(delay)
    raise TransientRegistryError(
        f"{identity} exhausted three attempts or its {budget}-second retry budget; last failure: {last_failure}; "
        "availability is unproven; retry verification with retained evidence"
    )
