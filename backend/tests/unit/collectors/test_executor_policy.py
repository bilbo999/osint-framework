"""Executor policy: `retry_on_status` (B1), errors caused by the target (B3), rate-limit wait (B4)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.collectors.base import Collector
from app.collectors.errors import (
    HttpPermanentError,
    HttpRateLimitedError,
    HttpStatusError,
    HttpTransientError,
    PermanentCollectorError,
    RateLimitedError,
    TargetInputError,
    TransientCollectorError,
)
from app.collectors.http import raise_for_status_mapped
from app.collectors.netguard import NonPublicDestinationError
from app.collectors.resilience import (
    RATE_LIMIT_WAIT_EXCEEDED,
    CircuitBreakerRegistry,
    CircuitState,
    DefaultResilientExecutor,
    InMemoryRateLimiter,
)
from app.core.config import CollectorConfig, RetryConfig
from app.domain import CollectorRunStatus, RateLimit, Target
from tests.fixtures.fakes import FakeClock, Script, make_collector

STATUS = CollectorRunStatus


def retry(*statuses: int, attempts: int = 3) -> RetryConfig:
    return RetryConfig(
        max_attempts=attempts,
        backoff_base_seconds=0.5,
        backoff_max_seconds=10,
        jitter=0.0,
        retry_on_status=list(statuses),
    )


def status_error(status: int, retry_after: float | None = None) -> HttpStatusError:
    if status == 429:
        return HttpRateLimitedError(status, retry_after)
    if status >= 500:
        return HttpTransientError(status)
    return HttpPermanentError(status)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def executor(clock: FakeClock) -> DefaultResilientExecutor:
    return DefaultResilientExecutor(
        InMemoryRateLimiter(clock, clock.sleep),
        CircuitBreakerRegistry(clock),
        sleep=clock.sleep,
        clock=clock,
    )


def collector(behavior: object, config: CollectorConfig, **update: object) -> Collector:
    cls = make_collector("scripted", behavior)  # type: ignore[arg-type]
    return cls(config.model_copy(update={"timeout_seconds": 1.0, **update}))


# ------------------------------------------------------------------- B1: retry_on_status
@pytest.mark.parametrize(
    ("listed", "status", "attempts", "run_status"),
    [
        ((503,), 503, 3, STATUS.ERROR),  # listed: retried until the attempts run out
        ((), 503, 1, STATUS.ERROR),  # not listed: fails at once, whatever the class says
        ((503,), 502, 1, STATUS.ERROR),  # a different 5xx is not listed either
        ((502, 503), 502, 3, STATUS.ERROR),
        ((429,), 429, 3, STATUS.RATE_LIMITED),
        ((), 429, 1, STATUS.RATE_LIMITED),  # still reported as rate limited, but not retried
        ((408,), 408, 3, STATUS.ERROR),  # a 4xx can be made retryable by configuration
        ((503,), 403, 1, STATUS.ERROR),
    ],
)
async def test_the_configured_statuses_decide_what_is_retried(
    executor: DefaultResilientExecutor,
    collector_config: CollectorConfig,
    domain_target: Target,
    listed: tuple[int, ...],
    status: int,
    attempts: int,
    run_status: CollectorRunStatus,
) -> None:
    script = Script(*[status_error(status)] * 3)
    config = collector_config.model_copy(update={"retry": retry(*listed)})

    outcome = await executor.run(collector(script, config), domain_target)

    assert (outcome.status, outcome.attempts, script.calls) == (run_status, attempts, attempts)


async def test_changing_the_list_changes_the_behaviour(
    executor: DefaultResilientExecutor, collector_config: CollectorConfig, domain_target: Target
) -> None:
    """The point of B1: the same 503, two configurations, two outcomes."""
    with_503 = Script(status_error(503), None)
    without = Script(status_error(503), None)

    retried = await executor.run(
        collector(with_503, collector_config.model_copy(update={"retry": retry(503)})),
        domain_target,
    )
    failed = await executor.run(
        collector(without, collector_config.model_copy(update={"retry": retry(500)})),
        domain_target,
    )

    assert (retried.status, with_503.calls) == (STATUS.SUCCESS, 2)
    assert (failed.status, without.calls) == (STATUS.ERROR, 1)
    assert failed.error == "HTTP 503"


async def test_retry_after_is_honoured_for_a_listed_429(
    executor: DefaultResilientExecutor,
    clock: FakeClock,
    collector_config: CollectorConfig,
    domain_target: Target,
) -> None:
    script = Script(status_error(429, retry_after=7), None)
    config = collector_config.model_copy(update={"retry": retry(429)})

    outcome = await executor.run(collector(script, config), domain_target)

    assert outcome.status is STATUS.SUCCESS
    assert clock.sleeps == [7]


async def test_real_responses_flow_through_raise_for_status(
    executor: DefaultResilientExecutor, collector_config: CollectorConfig, domain_target: Target
) -> None:
    """End to end from an httpx response: the helper raises, the executor applies the policy."""

    async def behave(_c: Collector, _t: Target) -> list[object]:
        raise_for_status_mapped(httpx.Response(504))
        return []

    config = collector_config.model_copy(update={"retry": retry(502, 503, 504)})
    outcome = await executor.run(collector(behave, config), domain_target)

    assert outcome.status is STATUS.ERROR
    assert outcome.attempts == 3
    assert outcome.error == "transient: HTTP 504"


def test_the_historical_exception_types_are_kept() -> None:
    assert isinstance(status_error(429), RateLimitedError)
    assert isinstance(status_error(503), TransientCollectorError)
    assert isinstance(status_error(403), PermanentCollectorError)
    assert status_error(429, 4).retry_after == 4


@pytest.mark.parametrize("bad", [[200], [399], [600], [404]])
def test_retry_on_status_only_accepts_error_statuses_but_not_404(bad: list[int]) -> None:
    with pytest.raises(ValueError, match=r"404|greater|less"):
        RetryConfig(
            max_attempts=1,
            backoff_base_seconds=1,
            backoff_max_seconds=1,
            jitter=0,
            retry_on_status=bad,
        )


# ------------------------------------------------------ B3: errors caused by the target
async def test_errors_caused_by_the_target_never_open_the_circuit(
    clock: FakeClock, collector_config: CollectorConfig, domain_target: Target
) -> None:
    breakers = CircuitBreakerRegistry(clock)
    executor = DefaultResilientExecutor(
        InMemoryRateLimiter(clock, clock.sleep), breakers, sleep=clock.sleep, clock=clock
    )
    breaker_config = collector_config.circuit_breaker.model_copy(update={"failure_threshold": 2})
    config = collector_config.model_copy(
        update={"retry": retry(attempts=1), "circuit_breaker": breaker_config}
    )
    bad_input = Script(
        TargetInputError("not a valid http(s) URL"),
        NonPublicDestinationError("destination is not a public address"),
        TargetInputError("response too large"),
        None,
    )
    scripted = collector(bad_input, config)

    outcomes = [await executor.run(scripted, domain_target) for _ in range(4)]

    assert [o.status for o in outcomes] == [
        STATUS.ERROR,
        STATUS.ERROR,
        STATUS.ERROR,
        STATUS.SUCCESS,
    ]
    assert [o.attempts for o in outcomes] == [1, 1, 1, 1]  # permanent: never retried
    assert outcomes[0].error == "TargetInputError: not a valid http(s) URL"
    assert breakers.states()["scripted"] is CircuitState.CLOSED


async def test_errors_of_the_source_still_open_the_circuit(
    clock: FakeClock, collector_config: CollectorConfig, domain_target: Target
) -> None:
    breakers = CircuitBreakerRegistry(clock)
    executor = DefaultResilientExecutor(
        InMemoryRateLimiter(clock, clock.sleep), breakers, sleep=clock.sleep, clock=clock
    )
    breaker_config = collector_config.circuit_breaker.model_copy(update={"failure_threshold": 2})
    config = collector_config.model_copy(
        update={"retry": retry(attempts=1), "circuit_breaker": breaker_config}
    )
    script = Script(
        PermanentCollectorError("unexpected RDAP response"),
        PermanentCollectorError("unexpected RDAP response"),
        None,
    )
    scripted = collector(script, config)

    outcomes = [await executor.run(scripted, domain_target) for _ in range(3)]

    assert [o.status for o in outcomes] == [STATUS.ERROR, STATUS.ERROR, STATUS.CIRCUIT_OPEN]


async def test_an_oversized_response_is_a_target_error() -> None:
    from app.collectors.http import build_http_client
    from app.core.config import HttpSection

    section = HttpSection(
        user_agent="t", connect_timeout_seconds=1, verify_tls=True, max_response_bytes=10
    )
    transport = httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 11))
    async with build_http_client(section, timeout_seconds=1, transport=transport) as client:
        with pytest.raises(TargetInputError, match="too large"):
            await client.get("https://example.com/")


# ------------------------------------------------------ B4: waiting for a rate-limit token
class HoldingLimiter:
    """A limiter that never grants a token (a source that allows one request per hour)."""

    def __init__(self) -> None:
        self.waiting = 0

    async def acquire(self, key: str, limit: RateLimit) -> None:
        self.waiting += 1
        await asyncio.sleep(3600)


async def test_the_wait_for_a_token_is_bounded_by_the_collector_timeout(
    clock: FakeClock, collector_config: CollectorConfig, domain_target: Target
) -> None:
    limiter = HoldingLimiter()
    executor = DefaultResilientExecutor(
        limiter, CircuitBreakerRegistry(clock), sleep=clock.sleep, clock=clock
    )
    script = Script()
    config = collector_config.model_copy(update={"retry": retry(attempts=3)})

    outcome = await executor.run(collector(script, config, timeout_seconds=0.05), domain_target)

    assert outcome.status is STATUS.RATE_LIMITED
    assert outcome.error == RATE_LIMIT_WAIT_EXCEEDED
    assert script.calls == 0  # nothing was sent to the source
    assert limiter.waiting == 1  # and it is not retried: the budget is already spent


async def test_a_limiter_that_times_out_by_itself_is_a_limiter_error_not_a_long_wait(
    clock: FakeClock, collector_config: CollectorConfig, domain_target: Target
) -> None:
    class Broken:
        async def acquire(self, key: str, limit: RateLimit) -> None:
            raise TimeoutError("redis socket")

    executor = DefaultResilientExecutor(
        Broken(), CircuitBreakerRegistry(clock), sleep=clock.sleep, clock=clock
    )

    outcome = await executor.run(collector(Script(), collector_config), domain_target)

    assert outcome.status is STATUS.ERROR
    assert outcome.error == "rate_limiter_error"


class Slot:
    """Stands in for the orchestrator's semaphore: records when it is held."""

    def __init__(self) -> None:
        self.held = False
        self.entries = 0

    async def __aenter__(self) -> None:
        self.held = True
        self.entries += 1

    async def __aexit__(self, *_exc: object) -> None:
        self.held = False


async def test_the_slot_is_held_only_while_the_collector_works(
    clock: FakeClock, collector_config: CollectorConfig, domain_target: Target
) -> None:
    slot = Slot()
    seen: dict[str, list[bool]] = {"acquire": [], "collect": [], "backoff": []}

    class Limiter:
        async def acquire(self, key: str, limit: RateLimit) -> None:
            seen["acquire"].append(slot.held)

    async def backoff_sleep(seconds: float) -> None:
        seen["backoff"].append(slot.held)

    async def behave(_c: Collector, _t: Target) -> list[object]:
        seen["collect"].append(slot.held)
        if len(seen["collect"]) == 1:
            raise TransientCollectorError("blip")
        return []

    executor = DefaultResilientExecutor(
        Limiter(), CircuitBreakerRegistry(clock), sleep=backoff_sleep, clock=clock
    )
    config = collector_config.model_copy(update={"retry": retry(attempts=2)})

    outcome = await executor.run(collector(behave, config), domain_target, slot)

    assert outcome.status is STATUS.SUCCESS
    assert slot.entries == 2  # one per attempt
    assert seen == {
        "acquire": [False, False],  # waiting for a token never occupies a slot
        "collect": [True, True],
        "backoff": [False],  # nor does backing off between attempts
    }


async def test_a_waiting_collector_does_not_starve_the_others_of_slots(
    clock: FakeClock, collector_config: CollectorConfig, domain_target: Target
) -> None:
    """One slot, a collector stuck on its rate limit, another one ready: the second still runs."""
    semaphore = asyncio.Semaphore(1)
    stuck = HoldingLimiter()
    ready_ran = asyncio.Event()

    class PerCollector:
        async def acquire(self, key: str, limit: RateLimit) -> None:
            if key == "slow":
                await stuck.acquire(key, limit)

    async def ok(_c: Collector, _t: Target) -> list[object]:
        ready_ran.set()
        return []

    executor = DefaultResilientExecutor(
        PerCollector(), CircuitBreakerRegistry(clock), sleep=clock.sleep, clock=clock
    )
    slow_cls = make_collector("slow", Script())
    ready_cls = make_collector("ready", ok)  # type: ignore[arg-type]
    config = collector_config.model_copy(update={"timeout_seconds": 30.0})
    slow = asyncio.create_task(executor.run(slow_cls(config), domain_target, semaphore))
    await asyncio.sleep(0)  # let it start waiting for its token

    ready = await asyncio.wait_for(
        executor.run(ready_cls(config), domain_target, semaphore), timeout=2
    )

    assert ready.status is STATUS.SUCCESS
    assert ready_ran.is_set()
    slow.cancel()
    with pytest.raises(asyncio.CancelledError):
        await slow
