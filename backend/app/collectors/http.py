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
    PermanentCollectorError,
    RateLimitedError,
    TransientCollectorError,
)
from app.core.config import HttpSection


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
        # declares a length, and re-check the real size otherwise.
        declared = response.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > http.max_response_bytes:
            await response.aclose()
            raise PermanentCollectorError("response too large")
        await response.aread()
        if len(response.content) > http.max_response_bytes:
            raise PermanentCollectorError("response too large")

    return httpx.AsyncClient(
        headers={"User-Agent": http.user_agent},
        timeout=httpx.Timeout(timeout_seconds, connect=http.connect_timeout_seconds),
        verify=http.verify_tls,
        follow_redirects=True,
        event_hooks={"response": [limit_response_size]},
        transport=transport,
    )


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
    """Translate an HTTP status into the collector error taxonomy.

    429 -> RateLimitedError(retry_after=Retry-After); 5xx -> TransientCollectorError;
    other 4xx -> PermanentCollectorError. 404 is NOT an error: "not found" is a legitimate
    answer whose meaning (no data vs. broken input) each collector decides.
    Transport-level failures (RequestError) are mapped by `mapped_http_errors`.
    """
    status = response.status_code
    if status < 400 or status == 404:
        return
    if status == 429:
        raise RateLimitedError(
            "HTTP 429", retry_after=_parse_retry_after(response.headers.get("Retry-After"))
        )
    if status >= 500:
        raise TransientCollectorError(f"HTTP {status}")
    raise PermanentCollectorError(f"HTTP {status}")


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
