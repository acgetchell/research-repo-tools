"""HTTPS download and failed-response ownership for package-managed requests."""

import http.client
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import cast, override


def _close_after_failure(close: Callable[[], None], error: BaseException) -> None:
    try:
        close()
    except BaseException as cleanup:
        raise BaseExceptionGroup("HTTP request and response cleanup failed", [error, cleanup]) from None


def close_http_error(error: urllib.error.HTTPError) -> None:
    """Close a failed response while retaining both errors if cleanup fails."""
    _close_after_failure(error.close, error)


@contextmanager
def closing_http_errors() -> Generator[None]:
    """Close HTTPError's response even when opening never enters a with block.

    Keep the original exception for callers that distinguish HTTP statuses. If
    closing also fails, retain both failures instead of losing the request error.
    Successful responses remain owned by the caller's response context manager.
    """
    try:
        yield
    except urllib.error.HTTPError as error:
        close_http_error(error)
        raise


def _require_https(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname in (None, "") or parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise ValueError("asset URL must be HTTPS without credentials or a fragment")


class HTTPSRedirect(urllib.request.HTTPRedirectHandler):
    """Validate each redirect before urllib can issue the next request."""

    def validate(self, url: str) -> None:
        _require_https(url)

    @override
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            self.validate(newurl)
        except ValueError as error:
            # urllib still owns the original response when it delegates here.
            # It closes it only if redirect construction succeeds.
            _close_after_failure(fp.close, error)
            raise
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@contextmanager
def open_https(request: str | urllib.request.Request, *, timeout: float, redirects: HTTPSRedirect | None = None) -> Generator[http.client.HTTPResponse]:
    """Open an HTTPS request with a per-socket timeout and close its response."""
    _require_https(request if isinstance(request, str) else request.full_url)
    opener = urllib.request.build_opener(redirects or HTTPSRedirect())
    try:
        with closing_http_errors(), opener.open(request, timeout=timeout) as response:
            _require_https(response.geturl())
            yield cast(http.client.HTTPResponse, response)
    except http.client.HTTPException as error:
        raise OSError(f"HTTP response failed: {error}") from error
