"""DefaultResilientExecutor: retries, backoff, timeouts, breaker, contract, never raises."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.collectors.base import Collector, CollectorDependencies
from app.collectors.errors import (
    CollectorContractError,
    CollectorTimeoutError,
    MissingApiKeyError,
    PermanentCollectorError,
    RateLimitedError,
    TransientCollectorError,
)
from app.collectors.resilience import (
    CircuitBreakerRegistry,
    CircuitState,
    DefaultResilientExecutor,
    InMemoryRateLimiter,
    compute_backoff,
)
from app.core.config import CollectorConfig, RetryConfig
from app.domain import CollectorRunStatus, Finding, FindingType, RateLimit, Target, TargetType
from tests.fixtures.fakes import FakeClock, Script, emitting, make_collector, sleeping

RETRY = RetryConfig(max_attempts=3, backoff_base_seconds=0.5, backoff_max_seconds=10, jitter=0.0)
STATUS = CollectorRunStatus


class RecordingLimiter:
    def __init__(self) -> None:
        self.keys: list[str] = []

    async def acquire(self, key: str, limit: RateLimit) -> None:
        self.keys.append(key)


class BrokenLimiter:
    async def acquire(self, key: str, limit: RateLimit) -> None:
        raise ConnectionError("redis down")


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def config(collector_config: CollectorConfig) -> CollectorConfig:
    return collector_config.model_copy(update={"retry": RETRY, "timeout_seconds": 1.0})


@pytest.fixture
def executor(clock: FakeClock) -> DefaultResilientExecutor:
    return DefaultResilientExecutor(
        InMemoryRateLimiter(clock, clock.sleep),
        CircuitBreakerRegistry(clock),
        sleep=clock.sleep,
        clock=clock,
    )


def build(
    behavior: object, config: CollectorConfig, deps: CollectorDependencies | None = None
) -> Collector:
    cls = make_collector("scripted", behavior)  # type: ignore[arg-type]
    return cls(config, deps)


async def test_success_returns_validated_findings(
    executor: DefaultResilientExecutor, config: CollectorConfig, domain_target: Target
) -> None:
    script = Script()
    outcome = await executor.run(build(script, config), domain_target)

    assert outcome.status is STATUS.SUCCESS
    assert outcome.attempts == 1
    assert len(outcome.findings) == 1
    assert outcome.error is None
    assert outcome.target_id == domain_target.id
    assert outcome.collector == "scripted"


async def test_timeout_is_retried_then_reported_as_timeout(
    executor: DefaultResilientExecutor,
    clock: FakeClock,
    config: CollectorConfig,
    domain_target: Target,
) -> None:
    config = config.model_copy(update={"timeout_seconds": 0.01})
    outcome = await executor.run(build(sleeping(5), config), domain_target)

    assert outcome.status is STATUS.TIMEOUT
    assert outcome.attempts == 3
    assert clock.sleeps == [
        compute_backoff(1, RETRY),
        compute_backoff(2, RETRY),
    ]  # no sleep after the last


async def test_collector_timeout_error_maps_to_timeout(
    executor: DefaultResilientExecutor, config: CollectorConfig, domain_target: Target
) -> None:
    script = Script(CollectorTimeoutError("slow"))
    outcome = await executor.run(build(script, config), domain_target)
    assert outcome.status is STATUS.TIMEOUT
    assert script.calls == 3


async def test_transient_errors_then_success(
    executor: DefaultResilientExecutor,
    clock: FakeClock,
    config: CollectorConfig,
    domain_target: Target,
) -> None:
    script = Script(TransientCollectorError("a"), TransientCollectorError("b"), None)
    outcome = await executor.run(build(script, config), domain_target)

    assert outcome.status is STATUS.SUCCESS
    assert outcome.attempts == 3
    assert clock.sleeps == [compute_backoff(1, RETRY), compute_backoff(2, RETRY)] == [0.5, 1.0]


async def test_transient_errors_exhaust_attempts(
    executor: DefaultResilientExecutor, config: CollectorConfig, domain_target: Target
) -> None:
    script = Script(TransientCollectorError("HTTP 503"))
    outcome = await executor.run(build(script, config), domain_target)
    assert outcome.status is STATUS.ERROR
    assert outcome.attempts == 3 == script.calls
    assert outcome.error == "transient: HTTP 503"


async def test_retry_after_overrides_backoff(
    executor: DefaultResilientExecutor,
    clock: FakeClock,
    config: CollectorConfig,
    domain_target: Target,
) -> None:
    script = Script(RateLimitedError(retry_after=7), None)
    outcome = await executor.run(build(script, config), domain_target)

    assert outcome.status is STATUS.SUCCESS
    assert clock.sleeps == [7]


async def test_rate_limited_without_retry_after_uses_backoff_and_reports_rate_limited(
    executor: DefaultResilientExecutor,
    clock: FakeClock,
    config: CollectorConfig,
    domain_target: Target,
) -> None:
    script = Script(RateLimitedError())
    outcome = await executor.run(build(script, config), domain_target)

    assert outcome.status is STATUS.RATE_LIMITED
    assert outcome.attempts == 3
    assert clock.sleeps == [0.5, 1.0]


async def test_retry_after_beyond_backoff_max_gives_up_without_waiting(
    executor: DefaultResilientExecutor,
    clock: FakeClock,
    config: CollectorConfig,
    domain_target: Target,
) -> None:
    script = Script(RateLimitedError(retry_after=3600))
    outcome = await executor.run(build(script, config), domain_target)

    assert outcome.status is STATUS.RATE_LIMITED
    assert outcome.attempts == 1 == script.calls
    assert clock.sleeps == []


async def test_permanent_error_is_not_retried(
    executor: DefaultResilientExecutor,
    clock: FakeClock,
    config: CollectorConfig,
    domain_target: Target,
) -> None:
    script = Script(PermanentCollectorError("HTTP 403"))
    outcome = await executor.run(build(script, config), domain_target)

    assert outcome.status is STATUS.ERROR
    assert outcome.attempts == 1 == script.calls
    assert outcome.error == "PermanentCollectorError: HTTP 403"
    assert clock.sleeps == []


async def test_contract_violation_is_an_error_without_retry(
    executor: DefaultResilientExecutor, config: CollectorConfig, domain_target: Target
) -> None:
    calls = 0

    async def wrong_type(collector: Collector, target: Target) -> list[Finding]:
        nonlocal calls
        calls += 1
        from tests.fixtures.fakes import observed

        return [observed(collector, target, "192.0.2.1", FindingType.IP_ADDRESS)]  # undeclared

    outcome = await executor.run(build(wrong_type, config), domain_target)

    assert outcome.status is STATUS.ERROR
    assert outcome.findings == []  # nothing invalid leaves the executor
    assert calls == 1
    assert outcome.error is not None
    assert outcome.error.startswith("contract:")


async def test_collector_raising_contract_error_is_not_retried(
    executor: DefaultResilientExecutor, config: CollectorConfig, domain_target: Target
) -> None:
    script = Script(CollectorContractError("bad"))
    outcome = await executor.run(build(script, config), domain_target)
    assert (outcome.status, outcome.attempts) == (STATUS.ERROR, 1)


async def test_unexpected_exception_is_contained_and_not_leaked(
    executor: DefaultResilientExecutor, config: CollectorConfig, domain_target: Target
) -> None:
    script = Script(RuntimeError("boom api_key=SUPERSECRET"))
    outcome = await executor.run(build(script, config), domain_target)

    assert outcome.status is STATUS.ERROR
    assert outcome.attempts == 1  # unknown failures are not retried
    assert outcome.error == "unexpected: RuntimeError"


async def test_error_messages_are_sanitized_and_bounded(
    executor: DefaultResilientExecutor, config: CollectorConfig, domain_target: Target
) -> None:
    script = Script(PermanentCollectorError("denied token=abc123 " + "x" * 500))
    outcome = await executor.run(build(script, config), domain_target)

    assert outcome.error is not None
    assert "abc123" not in outcome.error
    assert "[REDACTED]" in outcome.error
    assert len(outcome.error) <= 200


async def test_missing_api_key_is_skipped_without_calling_collect(
    executor: DefaultResilientExecutor, config: CollectorConfig, domain_target: Target
) -> None:
    script = Script()
    cls = make_collector("needs_key", script, key_env="FAKE_API_KEY")

    outcome = await executor.run(cls(config, CollectorDependencies()), domain_target)

    assert outcome.status is STATUS.SKIPPED
    assert outcome.error == "missing_api_key"
    assert outcome.attempts == 0 == script.calls


async def test_blank_api_key_counts_as_missing(
    executor: DefaultResilientExecutor, config: CollectorConfig, domain_target: Target
) -> None:
    cls = make_collector("needs_key", Script(), key_env="FAKE_API_KEY")
    deps = CollectorDependencies(api_key=SecretStr(""))
    outcome = await executor.run(cls(config, deps), domain_target)
    assert outcome.status is STATUS.SKIPPED


async def test_present_api_key_runs_the_collector(
    executor: DefaultResilientExecutor, config: CollectorConfig, domain_target: Target
) -> None:
    cls = make_collector("needs_key", Script(), key_env="FAKE_API_KEY")
    deps = CollectorDependencies(api_key=SecretStr("dummy-key"))
    outcome = await executor.run(cls(config, deps), domain_target)
    assert outcome.status is STATUS.SUCCESS


async def test_missing_api_key_error_raised_by_collector_is_skipped_not_a_breaker_failure(
    clock: FakeClock, config: CollectorConfig, domain_target: Target
) -> None:
    breakers = CircuitBreakerRegistry(clock)
    executor = DefaultResilientExecutor(
        RecordingLimiter(), breakers, sleep=clock.sleep, clock=clock
    )
    config = config.model_copy(
        update={
            "circuit_breaker": config.circuit_breaker.model_copy(update={"failure_threshold": 1})
        }
    )
    script = Script(MissingApiKeyError("no key"))

    for _ in range(3):
        outcome = await executor.run(build(script, config), domain_target)
        assert outcome.status is STATUS.SKIPPED
    assert script.calls == 3  # the breaker never opened
    assert breakers.states() == {"scripted": CircuitState.CLOSED}


async def test_unsupported_target_is_skipped(
    executor: DefaultResilientExecutor, config: CollectorConfig, investigation_id: object
) -> None:
    email = Target(investigation_id=uuid4(), type=TargetType.EMAIL, value="user@example.com")
    script = Script()
    outcome = await executor.run(build(script, config), email)
    assert outcome.status is STATUS.SKIPPED
    assert script.calls == 0


async def test_open_breaker_short_circuits_without_calling(
    clock: FakeClock, config: CollectorConfig, domain_target: Target
) -> None:
    breakers = CircuitBreakerRegistry(clock)
    executor = DefaultResilientExecutor(
        RecordingLimiter(), breakers, sleep=clock.sleep, clock=clock
    )
    config = config.model_copy(
        update={
            "circuit_breaker": config.circuit_breaker.model_copy(update={"failure_threshold": 1})
        }
    )
    script = Script(PermanentCollectorError("HTTP 403"))
    collector = build(script, config)

    first = await executor.run(collector, domain_target)
    second = await executor.run(collector, domain_target)

    assert first.status is STATUS.ERROR
    assert second.status is STATUS.CIRCUIT_OPEN
    assert second.attempts == 0
    assert script.calls == 1  # collect() was not called the second time


async def test_breaker_recovers_after_timeout(
    clock: FakeClock, config: CollectorConfig, domain_target: Target
) -> None:
    breakers = CircuitBreakerRegistry(clock)
    executor = DefaultResilientExecutor(
        RecordingLimiter(), breakers, sleep=clock.sleep, clock=clock
    )
    breaker_cfg = config.circuit_breaker.model_copy(
        update={"failure_threshold": 1, "recovery_timeout_seconds": 30}
    )
    config = config.model_copy(update={"circuit_breaker": breaker_cfg})
    script = Script(PermanentCollectorError("x"), None)
    collector = build(script, config)

    await executor.run(collector, domain_target)
    assert (await executor.run(collector, domain_target)).status is STATUS.CIRCUIT_OPEN
    clock.now += 30
    recovered = await executor.run(collector, domain_target)

    assert recovered.status is STATUS.SUCCESS
    assert breakers.states() == {"scripted": CircuitState.CLOSED}


async def test_breaker_opening_between_retries_stops_the_retries(
    clock: FakeClock, config: CollectorConfig, domain_target: Target
) -> None:
    executor = DefaultResilientExecutor(
        RecordingLimiter(), CircuitBreakerRegistry(clock), sleep=clock.sleep, clock=clock
    )
    retry = RETRY.model_copy(update={"max_attempts": 5})
    breaker_cfg = config.circuit_breaker.model_copy(update={"failure_threshold": 2})
    config = config.model_copy(update={"retry": retry, "circuit_breaker": breaker_cfg})
    script = Script(TransientCollectorError("HTTP 503"))

    outcome = await executor.run(build(script, config), domain_target)

    assert script.calls == 2 == outcome.attempts
    assert outcome.status is STATUS.ERROR


async def test_each_attempt_consumes_a_rate_limit_token(
    clock: FakeClock, config: CollectorConfig, domain_target: Target
) -> None:
    limiter = RecordingLimiter()
    executor = DefaultResilientExecutor(
        limiter, CircuitBreakerRegistry(clock), sleep=clock.sleep, clock=clock
    )
    script = Script(TransientCollectorError("x"), TransientCollectorError("y"), None)

    await executor.run(build(script, config), domain_target)

    assert limiter.keys == ["scripted"] * 3


async def test_rate_limiter_failure_is_contained(
    clock: FakeClock, config: CollectorConfig, domain_target: Target
) -> None:
    executor = DefaultResilientExecutor(
        BrokenLimiter(), CircuitBreakerRegistry(clock), sleep=clock.sleep, clock=clock
    )
    script = Script()
    outcome = await executor.run(build(script, config), domain_target)

    assert outcome.status is STATUS.ERROR
    assert outcome.error == "rate_limiter_error"
    assert script.calls == 0


async def test_effective_rate_limit_comes_from_config_override(
    clock: FakeClock, config: CollectorConfig, domain_target: Target
) -> None:
    seen: list[RateLimit] = []

    class Spy:
        async def acquire(self, key: str, limit: RateLimit) -> None:
            seen.append(limit)

    override = RateLimit(requests=1, per_seconds=5)
    config = config.model_copy(update={"rate_limit": override})
    executor = DefaultResilientExecutor(
        Spy(), CircuitBreakerRegistry(clock), sleep=clock.sleep, clock=clock
    )
    await executor.run(build(Script(), config), domain_target)
    assert seen == [override]


async def test_cancellation_is_not_swallowed_or_retried(
    config: CollectorConfig, domain_target: Target
) -> None:
    started = asyncio.Event()
    calls = 0

    async def hang(collector: Collector, target: Target) -> list[Finding]:
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.sleep(60)
        return []

    executor = DefaultResilientExecutor(RecordingLimiter(), CircuitBreakerRegistry())
    task = asyncio.create_task(executor.run(build(hang, config), domain_target))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == 1


async def test_duration_covers_waits(
    executor: DefaultResilientExecutor,
    clock: FakeClock,
    config: CollectorConfig,
    domain_target: Target,
) -> None:
    script = Script(TransientCollectorError("a"), None)
    outcome = await executor.run(build(script, config), domain_target)
    assert outcome.duration_seconds == pytest.approx(0.5)  # one fake backoff sleep


async def test_findings_values_are_preserved(
    executor: DefaultResilientExecutor, config: CollectorConfig, domain_target: Target
) -> None:
    behavior = emitting(
        [(FindingType.DOMAIN, "a.example.com"), (FindingType.DOMAIN, "b.example.com")]
    )
    outcome = await executor.run(build(behavior, config), domain_target)
    assert [f.value for f in outcome.findings] == ["a.example.com", "b.example.com"]
