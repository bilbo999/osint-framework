"""InMemoryRateLimiter: token bucket with injectable clock and sleep."""

from __future__ import annotations

import asyncio

import pytest

from app.collectors.resilience import InMemoryRateLimiter, RateLimiter
from app.domain import RateLimit
from tests.fixtures.fakes import FakeClock

LIMIT = RateLimit(requests=3, per_seconds=1)  # capacity 3, refill 3 tokens/second


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def limiter(clock: FakeClock) -> InMemoryRateLimiter:
    return InMemoryRateLimiter(clock, clock.sleep)


def test_implements_protocol(limiter: InMemoryRateLimiter) -> None:
    assert isinstance(limiter, RateLimiter)


async def test_calls_within_capacity_do_not_wait(
    limiter: InMemoryRateLimiter, clock: FakeClock
) -> None:
    for _ in range(3):
        await limiter.acquire("a", LIMIT)
    assert clock.sleeps == []


async def test_call_beyond_capacity_waits_one_refill_interval(
    limiter: InMemoryRateLimiter, clock: FakeClock
) -> None:
    for _ in range(4):
        await limiter.acquire("a", LIMIT)
    assert clock.sleeps == [pytest.approx(1 / LIMIT.refill_per_second)]


async def test_keys_are_independent(limiter: InMemoryRateLimiter, clock: FakeClock) -> None:
    for _ in range(3):
        await limiter.acquire("a", LIMIT)
    for _ in range(3):
        await limiter.acquire("b", LIMIT)  # its own full bucket
    assert clock.sleeps == []


async def test_tokens_refill_over_time(limiter: InMemoryRateLimiter, clock: FakeClock) -> None:
    for _ in range(3):
        await limiter.acquire("a", LIMIT)
    clock.now += 1.0  # a full second: bucket is full again
    for _ in range(3):
        await limiter.acquire("a", LIMIT)
    assert clock.sleeps == []


async def test_bucket_never_exceeds_capacity(
    limiter: InMemoryRateLimiter, clock: FakeClock
) -> None:
    await limiter.acquire("a", LIMIT)
    clock.now += 3600  # idle for an hour must not bank 10 800 tokens
    for _ in range(4):
        await limiter.acquire("a", LIMIT)
    assert len(clock.sleeps) == 1


async def test_burst_sets_the_bucket_size(limiter: InMemoryRateLimiter, clock: FakeClock) -> None:
    limit = RateLimit(requests=1, per_seconds=1, burst=5)
    for _ in range(5):
        await limiter.acquire("a", limit)
    assert clock.sleeps == []
    await limiter.acquire("a", limit)
    assert clock.sleeps == [pytest.approx(1.0)]


async def test_slow_rate_waits_proportionally(
    limiter: InMemoryRateLimiter, clock: FakeClock
) -> None:
    limit = RateLimit(requests=1, per_seconds=5)  # one call every 5 seconds
    await limiter.acquire("crtsh", limit)
    await limiter.acquire("crtsh", limit)
    assert clock.sleeps == [pytest.approx(5.0)]


async def test_concurrent_waiters_are_spaced_by_the_refill_rate(
    limiter: InMemoryRateLimiter, clock: FakeClock
) -> None:
    limit = RateLimit(requests=1, per_seconds=2)
    await asyncio.gather(*(limiter.acquire("a", limit) for _ in range(4)))
    # 1 immediate + 3 waits of 2 s each: nobody jumps the queue or double-spends a token.
    assert clock.now == pytest.approx(6.0)
    assert clock.sleeps == [pytest.approx(2.0)] * 3


async def test_works_with_the_real_clock_and_sleep() -> None:
    limiter = InMemoryRateLimiter()
    limit = RateLimit(requests=1000, per_seconds=1)
    await asyncio.wait_for(limiter.acquire("a", limit), timeout=1)
