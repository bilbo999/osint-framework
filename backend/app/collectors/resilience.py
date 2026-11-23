"""Resilience for collectors (SPECS.md §21): policy, rate limiters, circuit breaker, executor.

Phase 1 defined the policy and the protocols; Phase 3 (docs/phases/phase-03.md) adds the
implementations. Execution order for one (collector, target) call, implemented by
`DefaultResilientExecutor`:

    circuit_breaker.before_call()          -> CircuitOpenError  => CIRCUIT_OPEN, no retry
    for attempt in 1..retry.max_attempts:
        async with asyncio.timeout(timeout_seconds):      # bounded wait for a token; if it runs
            await rate_limiter.acquire(key)               # out: RATE_LIMITED, nothing was sent
        async with slot:                                  # concurrency slot: held only while
            async with asyncio.timeout(timeout_seconds):  # the collector actually works
                findings = await collector.collect(target)
        on success: circuit_breaker.record_success(); validate_output(); return SUCCESS
        on TransientCollectorError / timeout:
            circuit_breaker.record_failure(); sleep(compute_backoff(attempt, retry))
            (RateLimitedError.retry_after, when given, overrides the computed delay)
        on HttpStatusError: retried only if its status is in retry.retry_on_status
        on TargetInputError: ERROR, no retry, the breaker is NOT told (the source is fine)
        on PermanentCollectorError / CollectorContractError: record_failure(); ERROR
    after the last attempt: TIMEOUT or ERROR (the last error kind wins)

A failing collector never raises out of the executor: it always returns a
CollectorOutcome, so one failure cannot stop the investigation.
"""

from __future__ import annotations

import asyncio
import random
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, runtime_checkable
from uuid import UUID

import structlog
from redis.asyncio import Redis

from app.collectors.base import Collector
from app.collectors.errors import (
    CircuitOpenError,
    CollectorContractError,
    CollectorError,
    CollectorTimeoutError,
    HttpStatusError,
    MissingApiKeyError,
    RateLimitedError,
    TargetInputError,
    TransientCollectorError,
)
from app.core import metrics
from app.core.config import CircuitBreakerConfig, CollectorConfig, RetryConfig
from app.domain.enums import CollectorRunStatus
from app.domain.finding import Finding
from app.domain.rate_limit import RateLimit
from app.domain.target import Target

log = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ResiliencePolicy:
    """Everything the executor needs, resolved from collectors.yaml + class defaults."""

    timeout_seconds: float
    retry: RetryConfig
    circuit_breaker: CircuitBreakerConfig
    rate_limit: RateLimit

    @classmethod
    def for_collector(cls, collector: Collector) -> ResiliencePolicy:
        return cls.from_config(collector.config, default_rate_limit=collector.rate_limit)

    @classmethod
    def from_config(
        cls, config: CollectorConfig, default_rate_limit: RateLimit
    ) -> ResiliencePolicy:
        return cls(
            timeout_seconds=config.timeout_seconds,
            retry=config.retry,
            circuit_breaker=config.circuit_breaker,
            rate_limit=config.rate_limit or default_rate_limit,
        )


def compute_backoff(
    attempt: int,
    retry: RetryConfig,
    rng: Callable[[], float] = random.random,
) -> float:
    """Exponential backoff with "equal jitter", capped at backoff_max_seconds.

    attempt is 1-based (the delay *after* the attempt-th failure).
        base   = min(max, base_seconds * 2 ** (attempt - 1))
        delay  = base * (1 - jitter) + base * jitter * rng()
    jitter=0 gives the deterministic exponential sequence.
    """
    if attempt < 1:
        raise ValueError("attempt is 1-based")
    ceiling = min(retry.backoff_max_seconds, retry.backoff_base_seconds * 2.0 ** (attempt - 1))
    return ceiling * (1 - retry.jitter) + ceiling * retry.jitter * rng()


class CircuitState(StrEnum):
    CLOSED = "closed"  # calls flow; failures are counted
    OPEN = "open"  # calls rejected until recovery_timeout_seconds elapse
    HALF_OPEN = "half_open"  # up to half_open_max_calls trial calls allowed


@runtime_checkable
class RateLimiter(Protocol):
    """Token bucket keyed by collector name (shared across workers when Redis-backed).

    Phase 3 provides InMemoryRateLimiter (tests, inline mode) and RedisRateLimiter.
    """

    async def acquire(self, key: str, limit: RateLimit) -> None:
        """Wait until a token is available for `key`."""
        ...


@runtime_checkable
class CircuitBreaker(Protocol):
    """Per-collector breaker: CLOSED -> OPEN after `failure_threshold` consecutive
    failures; OPEN -> HALF_OPEN after `recovery_timeout_seconds`; HALF_OPEN -> CLOSED on
    success or back to OPEN on failure."""

    @property
    def state(self) -> CircuitState: ...

    async def before_call(self) -> None:
        """Raise CircuitOpenError if the call must not be attempted."""
        ...

    async def record_success(self) -> None: ...

    async def record_failure(self) -> None: ...


@dataclass(slots=True)
class CollectorOutcome:
    """Result of one (collector, target) execution. Persisted as a CollectorRun (Phase 2)."""

    collector: str
    target_id: UUID
    status: CollectorRunStatus
    findings: list[Finding] = field(default_factory=list)
    attempts: int = 0
    duration_seconds: float = 0.0
    error: str | None = None  # short, sanitized message; never secrets or raw payloads


@runtime_checkable
class ResilientExecutor(Protocol):
    """Runs a collector under its ResiliencePolicy. Must never raise for collector errors."""

    async def run(
        self,
        collector: Collector,
        target: Target,
        slot: AbstractAsyncContextManager[object] | None = None,
    ) -> CollectorOutcome:
        """`slot` (e.g. the orchestrator's semaphore) is entered only around each `collect()`
        call, so waiting for a rate-limit token or backing off never occupies a slot."""
        ...


# =============================================================================== rate limiting
#: Tolerance for float rounding when comparing the token count with 1.
_TOKEN_EPSILON = 1e-9


@dataclass(slots=True)
class _Bucket:
    tokens: float
    updated: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class InMemoryRateLimiter:
    """Token bucket per key, local to the process (tests, inline mode, single worker).

    Waiters of one key are served in FIFO order (they queue on the bucket lock).
    `clock`/`sleep` are injectable so tests never wait for real time.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._buckets: dict[str, _Bucket] = {}

    async def acquire(self, key: str, limit: RateLimit) -> None:
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = _Bucket(float(limit.capacity), self._clock())
        refill = limit.refill_per_second
        async with bucket.lock:
            while True:
                now = self._clock()
                elapsed = max(0.0, now - bucket.updated)
                bucket.tokens = min(float(limit.capacity), bucket.tokens + elapsed * refill)
                bucket.updated = now
                if bucket.tokens >= 1.0 - _TOKEN_EPSILON:
                    bucket.tokens = max(0.0, bucket.tokens - 1.0)
                    return
                await self._sleep((1.0 - bucket.tokens) / refill)


#: Atomic token bucket. Time comes from the Redis server (TIME) so every worker shares one
#: clock. Returns 0 when a token was taken, otherwise the milliseconds to wait before retrying.
_BUCKET_SCRIPT = """
local capacity = tonumber(ARGV[1])
local refill = tonumber(ARGV[2])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local data = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil or ts == nil then
  tokens = capacity
  ts = now
end
tokens = math.min(capacity, tokens + math.max(0, now - ts) * refill / 1000)
local wait = 0
if tokens >= 1 - 1e-9 then
  tokens = math.max(0, tokens - 1)
else
  wait = math.ceil((1 - tokens) * 1000 / refill)
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', now)
redis.call('PEXPIRE', KEYS[1], math.ceil(capacity * 1000 / refill) + 1000)
return wait
"""


class RedisRateLimiter:
    """Token bucket shared by every worker through Redis (ADR-002)."""

    def __init__(
        self,
        redis: Redis,
        prefix: str = "osint:rl:",
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._script = redis.register_script(_BUCKET_SCRIPT)
        self._prefix = prefix
        self._sleep = sleep

    async def acquire(self, key: str, limit: RateLimit) -> None:
        redis_key = f"{self._prefix}{key}"
        while True:
            wait_ms = int(
                await self._script(keys=[redis_key], args=[limit.capacity, limit.refill_per_second])
            )
            if wait_ms <= 0:
                return
            await self._sleep(wait_ms / 1000)


# ============================================================================ circuit breaker
class InMemoryCircuitBreaker:
    """Per-process breaker (Phase 3 design): it protects the source, no consensus needed.

    CLOSED  --failure_threshold consecutive failures-->  OPEN
    OPEN    --recovery_timeout_seconds elapsed-------->  HALF_OPEN (lazily, on access)
    HALF_OPEN admits `half_open_max_calls` trial calls; a success closes, a failure re-opens.
    """

    def __init__(
        self, policy: CircuitBreakerConfig, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._policy = policy
        self._clock = clock
        self._state = CircuitState.CLOSED
        self._failures = 0
        self._since = 0.0  # when the current OPEN / HALF_OPEN period started
        self._trial_calls = 0

    @property
    def state(self) -> CircuitState:
        self._refresh()
        return self._state

    async def before_call(self) -> None:
        self._refresh()
        if self._state is CircuitState.OPEN:
            raise CircuitOpenError("circuit open")
        if self._state is CircuitState.HALF_OPEN:
            if self._trial_calls >= self._policy.half_open_max_calls:
                # A trial whose result never arrived (cancelled) must not wedge the breaker.
                if self._clock() - self._since < self._policy.recovery_timeout_seconds:
                    raise CircuitOpenError("circuit half-open: trial call in progress")
                self._enter(CircuitState.HALF_OPEN)
            self._trial_calls += 1

    async def record_success(self) -> None:
        self._refresh()
        if self._state is CircuitState.HALF_OPEN:
            self._enter(CircuitState.CLOSED)
        elif self._state is CircuitState.CLOSED:
            self._failures = 0

    async def record_failure(self) -> None:
        self._refresh()
        if self._state is CircuitState.HALF_OPEN:
            self._enter(CircuitState.OPEN)
        elif self._state is CircuitState.CLOSED:
            self._failures += 1
            if self._failures >= self._policy.failure_threshold:
                self._enter(CircuitState.OPEN)

    def _refresh(self) -> None:
        if (
            self._state is CircuitState.OPEN
            and self._clock() - self._since >= self._policy.recovery_timeout_seconds
        ):
            self._enter(CircuitState.HALF_OPEN)

    def _enter(self, state: CircuitState) -> None:
        self._state = state
        self._since = self._clock()
        self._failures = 0
        self._trial_calls = 0


BreakerFactory = Callable[[CircuitBreakerConfig, Callable[[], float]], CircuitBreaker]


class CircuitBreakerRegistry:
    """One breaker per collector name, created lazily with the collector's policy."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        factory: BreakerFactory = InMemoryCircuitBreaker,
    ) -> None:
        self._clock = clock
        self._factory = factory
        self._breakers: dict[str, CircuitBreaker] = {}

    def get(self, collector: str, policy: CircuitBreakerConfig) -> CircuitBreaker:
        breaker = self._breakers.get(collector)
        if breaker is None:
            breaker = self._breakers[collector] = self._factory(policy, self._clock)
        return breaker

    def states(self) -> dict[str, CircuitState]:
        return {name: breaker.state for name, breaker in sorted(self._breakers.items())}


# ==================================================================================== executor
MISSING_API_KEY = "missing_api_key"
UNSUPPORTED_TARGET = "unsupported_target"
RATE_LIMITER_ERROR = "rate_limiter_error"
RATE_LIMIT_WAIT_EXCEEDED = "rate_limit_wait_exceeded"

#: Bounds the size of `CollectorOutcome.error` (it is also persisted and logged).
MAX_ERROR_MESSAGE_CHARS = 200

_CREDENTIAL_PAIR = re.compile(
    r"(?i)([\w-]*(?:key|token|secret|passw\w*|authorization|cookie)[\w-]*)\s*[=:]\s*\S+"
)


def _sanitize(message: str) -> str:
    return _CREDENTIAL_PAIR.sub(r"\1=[REDACTED]", message)[:MAX_ERROR_MESSAGE_CHARS]


@dataclass(frozen=True, slots=True)
class _Failure:
    status: CollectorRunStatus
    error: str
    retryable: bool
    retry_after: float | None = None
    counts_against_breaker: bool = True


def _classify(exc: Exception, retry: RetryConfig) -> _Failure:
    """Map what a collector (or output validation) raised to a status and a retry decision."""
    if isinstance(exc, MissingApiKeyError):
        return _Failure(CollectorRunStatus.SKIPPED, MISSING_API_KEY, False, None, False)
    if isinstance(exc, TimeoutError | CollectorTimeoutError):
        return _Failure(CollectorRunStatus.TIMEOUT, "timeout", True)
    if isinstance(exc, HttpStatusError):
        # Which statuses are worth retrying is configuration (retry.retry_on_status), not code.
        retryable = exc.status in retry.retry_on_status
        if exc.status == 429:
            return _Failure(
                CollectorRunStatus.RATE_LIMITED, "rate_limited", retryable, exc.retry_after
            )
        if retryable:
            return _Failure(CollectorRunStatus.ERROR, _sanitize(f"transient: {exc}"), True)
        return _Failure(CollectorRunStatus.ERROR, _sanitize(str(exc)), False)
    if isinstance(exc, RateLimitedError):
        return _Failure(CollectorRunStatus.RATE_LIMITED, "rate_limited", True, exc.retry_after)
    if isinstance(exc, TransientCollectorError):
        return _Failure(CollectorRunStatus.ERROR, _sanitize(f"transient: {exc}"), True)
    if isinstance(exc, CollectorContractError):
        return _Failure(CollectorRunStatus.ERROR, _sanitize(f"contract: {exc}"), False)
    if isinstance(exc, TargetInputError):
        # The target is at fault (bad URL, refused destination, oversized answer), not the source.
        return _Failure(
            CollectorRunStatus.ERROR, _sanitize(f"{type(exc).__name__}: {exc}"), False, None, False
        )
    if isinstance(exc, CollectorError):
        return _Failure(CollectorRunStatus.ERROR, _sanitize(f"{type(exc).__name__}: {exc}"), False)
    # A bug or an unforeseen library error: only the type is kept (messages may embed URLs
    # with credentials). Retrying an unknown failure would just repeat it.
    return _Failure(CollectorRunStatus.ERROR, f"unexpected: {type(exc).__name__}", False)


class DefaultResilientExecutor:
    """Runs one collector on one target under its `ResiliencePolicy`.

    Never raises on collector failures; only task cancellation propagates (it must not be
    retried or swallowed).
    """

    def __init__(
        self,
        rate_limiter: RateLimiter,
        breakers: CircuitBreakerRegistry,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rate_limiter = rate_limiter
        self._breakers = breakers
        self._sleep = sleep
        self._clock = clock

    async def run(
        self,
        collector: Collector,
        target: Target,
        slot: AbstractAsyncContextManager[object] | None = None,
    ) -> CollectorOutcome:
        started = self._clock()
        slot = slot if slot is not None else nullcontext()
        name = collector.name

        def outcome(
            status: CollectorRunStatus,
            attempts: int,
            findings: list[Finding] | None = None,
            error: str | None = None,
        ) -> CollectorOutcome:
            return CollectorOutcome(
                collector=name,
                target_id=target.id,
                status=status,
                findings=findings or [],
                attempts=attempts,
                duration_seconds=max(0.0, self._clock() - started),
                error=error,
            )

        if not collector.supports(target):
            return outcome(CollectorRunStatus.SKIPPED, 0, error=UNSUPPORTED_TARGET)
        key = collector.deps.api_key
        if collector.requires_api_key and (key is None or not key.get_secret_value()):
            return outcome(CollectorRunStatus.SKIPPED, 0, error=MISSING_API_KEY)

        policy = ResiliencePolicy.for_collector(collector)
        breaker = self._breakers.get(name, policy.circuit_breaker)
        try:
            await breaker.before_call()
        except CircuitOpenError:
            return outcome(CollectorRunStatus.CIRCUIT_OPEN, 0, error="circuit_open")

        last = _Failure(CollectorRunStatus.ERROR, "no attempt was made", False)
        attempts = 0
        for attempt in range(1, policy.retry.max_attempts + 1):
            attempts = attempt
            if attempt > 1:
                try:  # the breaker may have opened while this call was backing off
                    await breaker.before_call()
                except CircuitOpenError:
                    attempts = attempt - 1  # this attempt never ran
                    break
            # Each attempt consumes a token, so retries respect the source's rate limit. The wait
            # is bounded by the collector's timeout: a queue that long (one request per hour,
            # a hundred targets) ends as RATE_LIMITED instead of sleeping until the run times out.
            wait = asyncio.timeout(policy.timeout_seconds)
            try:
                async with wait:
                    await self._rate_limiter.acquire(name, policy.rate_limit)
            except TimeoutError:
                if wait.expired():
                    log.warning("rate_limit_wait_exceeded", collector=name)
                    return outcome(
                        CollectorRunStatus.RATE_LIMITED, attempt - 1, error=RATE_LIMIT_WAIT_EXCEEDED
                    )
                log.warning("rate_limiter_failed", collector=name, error="TimeoutError")
                return outcome(CollectorRunStatus.ERROR, attempt - 1, error=RATE_LIMITER_ERROR)
            except Exception as exc:  # e.g. Redis unavailable: fail closed, source untouched
                log.warning("rate_limiter_failed", collector=name, error=type(exc).__name__)
                return outcome(CollectorRunStatus.ERROR, attempt - 1, error=RATE_LIMITER_ERROR)
            try:
                async with slot, asyncio.timeout(policy.timeout_seconds):
                    findings = await collector.collect(target)
                checked = collector.validate_output(target, findings)
            except Exception as exc:  # CancelledError is a BaseException: it propagates
                last = _classify(exc, policy.retry)
                log.debug("collector_attempt_exception", collector=name, exc_info=True)
                if last.counts_against_breaker:
                    await breaker.record_failure()
                delay = self._retry_delay(last, attempt, policy)
                log.warning(
                    "collector_attempt_failed",
                    collector=name,
                    attempt=attempt,
                    max_attempts=policy.retry.max_attempts,
                    status=last.status.value,
                    error=last.error,
                    retry_in=delay,
                )
                if delay is None or attempt == policy.retry.max_attempts:
                    break
                metrics.observe_retry(name)
                await self._sleep(delay)
            else:
                await breaker.record_success()
                return outcome(CollectorRunStatus.SUCCESS, attempt, checked)
        return outcome(last.status, attempts, error=last.error)

    @staticmethod
    def _retry_delay(failure: _Failure, attempt: int, policy: ResiliencePolicy) -> float | None:
        """Seconds to wait before the next attempt, or None when retrying is pointless.

        A source-provided Retry-After wins over the computed backoff, but when it exceeds
        `backoff_max_seconds` the source asks for more patience than a collector slot may
        spend: give up instead of stalling the investigation.
        """
        if not failure.retryable:
            return None
        if failure.retry_after is not None:
            if failure.retry_after > policy.retry.backoff_max_seconds:
                return None
            return max(0.0, failure.retry_after)
        return compute_backoff(attempt, policy.retry)
