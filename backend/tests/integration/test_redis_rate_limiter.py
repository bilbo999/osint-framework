"""RedisRateLimiter against a REAL Redis. Skipped unless OSINT_TEST_REDIS_URL is set.

    OSINT_TEST_REDIS_URL=redis://localhost:6379/15 uv run pytest -m integration -q

Keys use a random prefix and are deleted afterwards, but use a throw-away database anyway.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from app.collectors.resilience import RateLimiter, RedisRateLimiter
from app.domain import RateLimit

REDIS_URL = os.environ.get("OSINT_TEST_REDIS_URL", "")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not REDIS_URL, reason="OSINT_TEST_REDIS_URL not set"),
]

#: Capacity 2, refill 5 tokens/second => a missing token is back after ~0.2 s.
LIMIT = RateLimit(requests=2, per_seconds=0.4)


@pytest.fixture
async def redis() -> AsyncIterator[Redis]:
    client = Redis.from_url(REDIS_URL)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
async def prefix(redis: Redis) -> AsyncIterator[str]:
    value = f"osint:test:{uuid4().hex}:"
    yield value
    async for key in redis.scan_iter(match=f"{value}*"):
        await redis.delete(key)


class RecordingSleep:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        await asyncio.sleep(seconds)


async def test_implements_protocol(redis: Redis, prefix: str) -> None:
    assert isinstance(RedisRateLimiter(redis, prefix), RateLimiter)


async def test_two_limiters_share_the_same_bucket(redis: Redis, prefix: str) -> None:
    sleeps_a, sleeps_b = RecordingSleep(), RecordingSleep()
    a = RedisRateLimiter(redis, prefix, sleep=sleeps_a)
    b = RedisRateLimiter(redis, prefix, sleep=sleeps_b)

    await a.acquire("crtsh", LIMIT)  # bucket capacity is 2: these two are immediate...
    await b.acquire("crtsh", LIMIT)
    assert sleeps_a.calls == sleeps_b.calls == []

    started = time.perf_counter()
    await a.acquire("crtsh", LIMIT)  # ...the third, from either limiter, must wait
    elapsed = time.perf_counter() - started

    assert sleeps_a.calls, "the shared bucket was empty, so the third call has to wait"
    assert 0.1 <= elapsed < 2


async def test_keys_do_not_share_tokens(redis: Redis, prefix: str) -> None:
    sleep = RecordingSleep()
    limiter = RedisRateLimiter(redis, prefix, sleep=sleep)

    for key in ("a", "b"):
        for _ in range(LIMIT.capacity):
            await limiter.acquire(key, LIMIT)

    assert sleep.calls == []


async def test_concurrent_acquires_never_exceed_the_rate(redis: Redis, prefix: str) -> None:
    limiters = [RedisRateLimiter(redis, prefix) for _ in range(3)]
    calls = 6  # capacity 2 + 4 refills at 5/s => at least ~0.8 s

    started = time.perf_counter()
    await asyncio.gather(*(limiters[i % 3].acquire("burst", LIMIT) for i in range(calls)))
    elapsed = time.perf_counter() - started

    assert elapsed >= (calls - LIMIT.capacity) / LIMIT.refill_per_second * 0.8


async def test_bucket_expires_so_idle_keys_do_not_accumulate(redis: Redis, prefix: str) -> None:
    limiter = RedisRateLimiter(redis, prefix)
    await limiter.acquire("ephemeral", LIMIT)

    ttl_ms = await redis.pttl(f"{prefix}ephemeral")

    assert 0 < ttl_ms < 10_000
