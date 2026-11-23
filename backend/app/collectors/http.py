"""Shared HTTP client and error mapping for collectors (SPECS.md §21, §33).

Collectors never build their own `httpx.AsyncClient`: they receive the shared one through
`CollectorDependencies.http_client`, created here with the generic User-Agent from
`settings.http` (never personal data or contact details), TLS verification and a response
size cap. Bodies and headers are never logged.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from app.collectors.errors import (
    CollectorTimeoutError,
    HttpPermanentError,
    HttpRateLimitedError,
    HttpTransientError,
    TargetInputError,
    TransientCollectorError,
)
from app.core.config import HttpSection

#: Request extension: the caller reads the body itself (`read_capped`), e.g. only its first KiB.
#: The shared client then caps nothing eagerly, so a huge page is never pulled in full.
STREAM_BODY = "osint_stream_body"


def build_http_client(
    http: HttpSection,
    *,
    timeout_seconds: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Create the shared client. `timeout_seconds` bounds each network read; the executor
    enforces the (per-collector) total timeout. The caller owns the client and must close it."""

    async def limit_response_size(response: httpx.Response) -> None:
        # Hooks run before the body is read: refuse oversized payloads early when the server
        # declares a length, and otherwise stop reading as soon as the cap is crossed.
        if response.request.extensions.get(STREAM_BODY):
            return  # the caller reads (and bounds) the body itself
        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > http.max_response_bytes:
            await response.aclose()
            raise TargetInputError("response too large")
        body = await read_capped(response, http.max_response_bytes, truncate=False)
        # What `aread()` would have stored, without its unbounded read.
        response._content = body

    return httpx.AsyncClient(
        headers={"User-Agent": http.user_agent},
        timeout=httpx.Timeout(timeout_seconds, connect=http.connect_timeout_seconds),
        verify=http.verify_tls,
        follow_redirects=True,
        event_hooks={"response": [limit_response_size]},
        transport=transport,
    )


async def read_capped(response: httpx.Response, limit: int, *, truncate: bool) -> bytes:
    """Read at most `limit` DECODED bytes of the body, never more than one chunk beyond it.

    `truncate=True` returns the first `limit` bytes and closes the response (the rest is never
    downloaded); `truncate=False` treats a longer body as an error. Decoding happens before the
    count, so a small compressed payload cannot expand past the cap.
    """
    chunks: list[bytes] = []
    size = 0
    try:
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > limit:
                if not truncate:
                    raise TargetInputError("response too large")
                chunks.append(chunk[: len(chunk) - (size - limit)])
                break
            chunks.append(chunk)
    finally:
        await response.aclose()
    return b"".join(chunks)


def _parse_retry_after(value: str | None) -> float | None:
    """Retry-After is either delta-seconds or an HTTP date."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())


def raise_for_status_mapped(response: httpx.Response) -> None:
    """Raise `HttpStatusError` for an error status; 404 and anything below 400 pass.

    404 is NOT an error: "not found" is a legitimate answer whose meaning (no data vs. broken
    input) each collector decides. The raised error carries the status and `Retry-After`; whether
    it is retried follows `retry.retry_on_status` (applied by the executor, so it holds for every
    collector, plugins included). The subclass only keeps the historical taxonomy for callers that
    catch by type: 429 -> `RateLimitedError`, 5xx -> `TransientCollectorError`, other 4xx ->
    `PermanentCollectorError`. Transport-level failures are mapped by `mapped_http_errors`.
    """
    status = response.status_code
    if status < 400 or status == 404:
        return
    if status == 429:
        raise HttpRateLimitedError(status, _parse_retry_after(response.headers.get("Retry-After")))
    if status >= 500:
        raise HttpTransientError(status)
    raise HttpPermanentError(status)


@contextmanager
def mapped_http_errors() -> Iterator[None]:
    """Map httpx transport errors raised inside the block to collector errors.

    Timeouts -> CollectorTimeoutError; any other RequestError -> TransientCollectorError.
    Only the exception type is kept: httpx messages can embed the request URL.
    """
    try:
        yield
    except httpx.TimeoutException as exc:
        raise CollectorTimeoutError(type(exc).__name__) from exc
    except httpx.RequestError as exc:
        raise TransientCollectorError(type(exc).__name__) from exc
