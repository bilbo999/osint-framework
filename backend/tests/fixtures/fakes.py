"""Fakes shared by tests. No network access, no real waiting unless a test asks for it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from typing import ClassVar

from app.collectors.base import Collector
from app.core.config import AppConfig, CollectorOverride, RetryConfig
from app.domain import (
    EvidenceKind,
    Finding,
    FindingType,
    RateLimit,
    Source,
    SourceKind,
    Target,
    TargetType,
)

FAKE_SOURCE = Source(
    name="fake_source", display_name="Fake source", kind=SourceKind.SYNTHETIC, is_synthetic=True
)

#: Plenty of room: tests that are not about rate limiting never wait for a token.
UNLIMITED = RateLimit(requests=1000, per_seconds=1)


class FakeClock:
    """Monotonic clock whose `sleep` advances time instantly (and records the request)."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)  # let other tasks run, like a real sleep would


class EchoCollector(Collector):
    """Returns the target value as a single OBSERVED finding with evidence."""

    name: ClassVar[str] = "echo"
    description: ClassVar[str] = "Echoes the target (test double)."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.DOMAIN})
    source: ClassVar[Source] = FAKE_SOURCE
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=10, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset({FindingType.DOMAIN})

    async def collect(self, target: Target) -> list[Finding]:
        return [observed(self, target, target.value)]


def observed(
    collector: Collector,
    target: Target,
    value: str,
    finding_type: FindingType = FindingType.DOMAIN,
) -> Finding:
    """One OBSERVED finding (with its evidence) as a well-behaved collector would build it."""
    evidence = collector.new_evidence(
        target,
        kind=EvidenceKind.SYNTHETIC,
        content=json.dumps({"value": value}),
        request_summary=f"fake {value}",
    )
    return collector.new_finding(
        target, type=finding_type, value=value, raw_value={"value": value}, evidence=evidence
    )


Behavior = Callable[[Collector, Target], Awaitable[list[Finding]]]


def make_collector(
    collector_name: str,
    behavior: Behavior,
    *,
    targets: frozenset[TargetType] = frozenset({TargetType.DOMAIN}),
    types: frozenset[FindingType] = frozenset({FindingType.DOMAIN}),
    key_env: str | None = None,
    limit: RateLimit = UNLIMITED,
) -> type[Collector]:
    """Build a collector class whose `collect` runs `behavior`."""

    class Scripted(Collector):
        name: ClassVar[str] = collector_name
        description: ClassVar[str] = f"Scripted test collector {collector_name}."
        supported_targets: ClassVar[frozenset[TargetType]] = targets
        source: ClassVar[Source] = FAKE_SOURCE
        requires_api_key: ClassVar[bool] = key_env is not None
        api_key_env: ClassVar[str | None] = key_env
        rate_limit: ClassVar[RateLimit] = limit
        data_types: ClassVar[frozenset[FindingType]] = types

        async def collect(self, target: Target) -> list[Finding]:
            return await behavior(self, target)

    Scripted.__name__ = Scripted.__qualname__ = f"Scripted_{collector_name}"
    return Scripted


class Script:
    """Behavior that follows a list of steps, one per call (the last one repeats).

    A step is an exception to raise, or None to succeed with one echo finding.
    """

    def __init__(self, *steps: Exception | None) -> None:
        self.steps = steps or (None,)
        self.calls = 0

    async def __call__(self, collector: Collector, target: Target) -> list[Finding]:
        step = self.steps[min(self.calls, len(self.steps) - 1)]
        self.calls += 1
        if step is not None:
            raise step
        return [observed(collector, target, target.value)]


def sleeping(seconds: float) -> Behavior:
    """Behavior that really sleeps `seconds` (asyncio) and then echoes the target."""

    async def behavior(collector: Collector, target: Target) -> list[Finding]:
        await asyncio.sleep(seconds)
        return [observed(collector, target, target.value)]

    return behavior


def emitting(values: Sequence[tuple[FindingType, str]]) -> Behavior:
    """Behavior that returns one finding per (type, value)."""

    async def behavior(collector: Collector, target: Target) -> list[Finding]:
        return [observed(collector, target, value, kind) for kind, value in values]

    return behavior


def fast_retry(max_attempts: int = 1) -> RetryConfig:
    return RetryConfig(
        max_attempts=max_attempts, backoff_base_seconds=0.5, backoff_max_seconds=10, jitter=0.0
    )


def execution_config(
    base: AppConfig,
    *,
    overrides: dict[str, CollectorOverride] | None = None,
    **execution: object,
) -> AppConfig:
    """Copy of `base` with one attempt per collector and the given execution/collector tweaks."""
    defaults = base.collectors.defaults.model_copy(
        update={"retry": fast_retry(1), "timeout_seconds": 5.0}
    )
    collectors = base.collectors.model_copy(
        update={"defaults": defaults, "collectors": overrides or {}}
    )
    settings = base.settings.model_copy(
        update={"execution": base.settings.execution.model_copy(update=execution)}
    )
    return base.model_copy(update={"collectors": collectors, "settings": settings})
