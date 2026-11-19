"""InMemoryCircuitBreaker and its registry."""

from __future__ import annotations

import pytest

from app.collectors.errors import CircuitOpenError
from app.collectors.resilience import (
    CircuitBreaker,
    CircuitBreakerRegistry,
    CircuitState,
    InMemoryCircuitBreaker,
)
from app.core.config import CircuitBreakerConfig
from tests.fixtures.fakes import FakeClock

POLICY = CircuitBreakerConfig(
    failure_threshold=3, recovery_timeout_seconds=60, half_open_max_calls=1
)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def breaker(clock: FakeClock) -> InMemoryCircuitBreaker:
    return InMemoryCircuitBreaker(POLICY, clock)


def state_of(breaker: CircuitBreaker) -> CircuitState:
    """Read the state through a function so mypy does not narrow it across awaits."""
    return breaker.state


async def trip(breaker: InMemoryCircuitBreaker) -> None:
    for _ in range(POLICY.failure_threshold):
        await breaker.record_failure()


def test_implements_protocol(breaker: InMemoryCircuitBreaker) -> None:
    assert isinstance(breaker, CircuitBreaker)
    assert state_of(breaker) is CircuitState.CLOSED


async def test_opens_after_failure_threshold(breaker: InMemoryCircuitBreaker) -> None:
    await breaker.record_failure()
    await breaker.record_failure()
    assert state_of(breaker) is CircuitState.CLOSED
    await breaker.before_call()  # still allowed

    await breaker.record_failure()

    assert state_of(breaker) is CircuitState.OPEN
    with pytest.raises(CircuitOpenError):
        await breaker.before_call()


async def test_success_resets_the_consecutive_failure_count(
    breaker: InMemoryCircuitBreaker,
) -> None:
    for _ in range(2):
        await breaker.record_failure()
    await breaker.record_success()
    for _ in range(2):
        await breaker.record_failure()
    assert state_of(breaker) is CircuitState.CLOSED


async def test_half_open_after_recovery_timeout(
    breaker: InMemoryCircuitBreaker, clock: FakeClock
) -> None:
    await trip(breaker)
    clock.now += 59.9
    assert state_of(breaker) is CircuitState.OPEN
    clock.now += 0.2
    assert state_of(breaker) is CircuitState.HALF_OPEN


async def test_half_open_success_closes(breaker: InMemoryCircuitBreaker, clock: FakeClock) -> None:
    await trip(breaker)
    clock.now += 60
    await breaker.before_call()  # the trial call
    await breaker.record_success()

    assert state_of(breaker) is CircuitState.CLOSED
    await breaker.before_call()
    # The failure count started from zero again.
    await breaker.record_failure()
    assert state_of(breaker) is CircuitState.CLOSED


async def test_half_open_failure_reopens_for_a_full_recovery_period(
    breaker: InMemoryCircuitBreaker, clock: FakeClock
) -> None:
    await trip(breaker)
    clock.now += 60
    await breaker.before_call()
    await breaker.record_failure()

    assert state_of(breaker) is CircuitState.OPEN
    clock.now += 59
    with pytest.raises(CircuitOpenError):
        await breaker.before_call()
    clock.now += 1
    assert state_of(breaker) is CircuitState.HALF_OPEN


async def test_half_open_limits_trial_calls(
    clock: FakeClock,
) -> None:
    breaker = InMemoryCircuitBreaker(POLICY.model_copy(update={"half_open_max_calls": 2}), clock)
    await trip(breaker)
    clock.now += 60

    await breaker.before_call()
    await breaker.before_call()
    with pytest.raises(CircuitOpenError):
        await breaker.before_call()


async def test_half_open_with_lost_trial_does_not_wedge(
    breaker: InMemoryCircuitBreaker, clock: FakeClock
) -> None:
    await trip(breaker)
    clock.now += 60
    await breaker.before_call()  # trial admitted, but its result never arrives (cancelled)
    with pytest.raises(CircuitOpenError):
        await breaker.before_call()

    clock.now += 60  # another recovery period later a new trial is allowed
    await breaker.before_call()


async def test_late_results_while_open_are_ignored(breaker: InMemoryCircuitBreaker) -> None:
    await trip(breaker)
    await breaker.record_success()  # a call that started before the breaker opened
    assert state_of(breaker) is CircuitState.OPEN


async def test_registry_returns_one_breaker_per_collector(clock: FakeClock) -> None:
    registry = CircuitBreakerRegistry(clock)
    a = registry.get("a", POLICY)
    assert registry.get("a", POLICY) is a
    assert registry.get("b", POLICY) is not a

    await trip(a)  # type: ignore[arg-type]
    assert registry.states() == {"a": CircuitState.OPEN, "b": CircuitState.CLOSED}
