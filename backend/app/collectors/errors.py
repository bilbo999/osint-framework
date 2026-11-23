"""Exceptions raised by collectors and the resilience layer.

Mapping to CollectorRunStatus (Phase 3 executor):
    CollectorTimeoutError    -> TIMEOUT
    RateLimitedError         -> RATE_LIMITED   (retryable after `retry_after`)
    CircuitOpenError         -> CIRCUIT_OPEN   (not retried)
    TransientCollectorError  -> retried, then ERROR
    PermanentCollectorError  -> ERROR          (not retried)
    TargetInputError         -> ERROR          (not retried, NOT counted by the circuit breaker)
    HttpStatusError          -> decided by `retry.retry_on_status` (see below)
    MissingApiKeyError       -> SKIPPED
    CollectorContractError   -> ERROR          (bug in the collector; never retried)
"""

from __future__ import annotations


class CollectorError(Exception):
    """Base class for every collector-related failure."""


class TransientCollectorError(CollectorError):
    """Temporary failure (network glitch, 5xx). Safe to retry."""


class PermanentCollectorError(CollectorError):
    """Failure that will not go away by retrying (4xx, bad input)."""


class TargetInputError(PermanentCollectorError):
    """Permanent failure caused by the target itself, not by the source: a malformed URL, a
    destination the framework refuses to contact, an answer too large to read. It says nothing
    about the health of the source, so the circuit breaker ignores it (five bad URLs must not
    switch the collector off for everybody else)."""


class CollectorTimeoutError(TransientCollectorError):
    """The collector exceeded its configured timeout."""


class RateLimitedError(TransientCollectorError):
    """The source (or our own limiter) refused the call for now."""

    def __init__(self, message: str = "rate limited", retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class CircuitOpenError(CollectorError):
    """The circuit breaker for this collector is open; the call was not attempted."""


class MissingApiKeyError(CollectorError):
    """The collector requires an API key that is not configured."""


class CollectorContractError(CollectorError):
    """The collector returned output that violates the Collector contract."""


class HttpStatusError(CollectorError):
    """The source answered with an error status (raised by `raise_for_status_mapped`).

    Whether the call is retried is a policy decision (`retry.retry_on_status` in collectors.yaml),
    so the executor classifies these by `status`. The subclasses below only keep the historical
    taxonomy for code that catches `RateLimitedError` / `TransientCollectorError` /
    `PermanentCollectorError` directly (429 / other 5xx / other 4xx).
    """

    def __init__(self, status: int, retry_after: float | None = None) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after


class HttpRateLimitedError(HttpStatusError, RateLimitedError):
    """HTTP 429."""


class HttpTransientError(HttpStatusError, TransientCollectorError):
    """HTTP 5xx."""


class HttpPermanentError(HttpStatusError, PermanentCollectorError):
    """Any other HTTP error status (4xx)."""
