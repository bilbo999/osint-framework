"""API rate limiting: fixed-window counters, Redis in production and memory in tests.

Distinct from `app.collectors.resilience` limiters, which pace *outgoing* requests to sources.
A Redis outage never blocks the API (fail-open, logged): the limiter protects, it does not gate.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import structlog
from redis.asyncio import Redis

log = structlog.get_logger(__name__)

KEY_PREFIX = "osint:api:rl:"


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    allowed: bool
    retry_after_seconds: int
    remaining: int


class ApiRateLimiter(Protocol):
    async def hit(self, key: str, limit: int, window_seconds: int) -> RateLimitDecision:
        """Count one request for `key`; refuse it when `limit` per window is exceeded."""
        ...


class InMemoryApiRateLimiter:
    """Single-process limiter (tests, development). `clock` is injectable (seconds)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._windows: dict[str, tuple[float, int]] = {}  # key -> (window start, count)

    async def hit(self, key: str, limit: int, window_seconds: int) -> RateLimitDecision:
        now = self._clock()
        start, count = self._windows.get(key, (now, 0))
        if now - start >= window_seconds:
            start, count = now, 0
        count += 1
        self._windows[key] = (start, count)
        if len(self._windows) > MAX_TRACKED_KEYS:
            self._evict(now, window_seconds)
        retry = max(1, math.ceil(start + window_seconds - now))
        return RateLimitDecision(count <= limit, retry, max(0, limit - count))

    def _evict(self, now: float, window_seconds: int) -> None:
        self._windows = {k: v for k, v in self._windows.items() if now - v[0] < window_seconds}


#: Upper bound for the in-memory table; expired windows are dropped when it is exceeded.
MAX_TRACKED_KEYS = 100_000


class RedisApiRateLimiter:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def hit(self, key: str, limit: int, window_seconds: int) -> RateLimitDecision:
        redis_key = f"{KEY_PREFIX}{key}"
        try:
            count = int(await self._redis.incr(redis_key))
            if count == 1:
                await self._redis.expire(redis_key, window_seconds)
            ttl = int(await self._redis.ttl(redis_key))
            if ttl < 0:  # a crash between INCR and EXPIRE left a key without expiry
                await self._redis.expire(redis_key, window_seconds)
                ttl = window_seconds
        except Exception as exc:
            log.warning("api_rate_limit_unavailable", error=type(exc).__name__)
            return RateLimitDecision(True, 0, limit)
        return RateLimitDecision(count <= limit, max(1, ttl), max(0, limit - count))
