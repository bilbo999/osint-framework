"""InvestigationOrchestrator over SQLite with fake collectors (no network, no real services)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from uuid import UUID

import pytest
from structlog.testing import capture_logs

from app.analyzers.correlation import CorrelationResult
from app.collectors.base import Collector, CollectorDependencies
from app.collectors.registry import CollectorRegistry
from app.collectors.resilience import (
    CircuitBreakerRegistry,
    CollectorOutcome,
    DefaultResilientExecutor,
    InMemoryRateLimiter,
)
from app.core.config import AppConfig, CollectorOverride
from app.db.uow import UnitOfWork
from app.domain import (
    CollectorRunStatus,
    Finding,
    FindingType,
    InvestigationStatus,
    Source,
    Target,
    TargetType,
)
from app.domain.records import CollectorRun
from app.schemas.investigation import TargetCreate
from app.services.correlation import CorrelationRunner
from app.services.errors import (
    InvestigationClosedError,
    InvestigationNotFoundError,
    PersistenceError,
)
from app.services.investigations import InvestigationService
from app.services.orchestrator import (
    RUN_FINISHED_ACTION,
    RUN_SKIPPED_ACTION,
    RUN_STARTED_ACTION,
    InvestigationOrchestrator,
    compute_final_status,
)
from app.services.persistence import FindingPersister
from tests.conftest import FIXED_NOW
from tests.fixtures.fakes import (
    FakeClock,
    Script,
    emitting,
    execution_config,
    make_collector,
    observed,
    sleeping,
)

STATUS = CollectorRunStatus
DOMAIN = frozenset({FindingType.DOMAIN})


# --------------------------------------------------------------------------------- harness
@dataclass
class Harness:
    orchestrator: InvestigationOrchestrator
    service: InvestigationService
    uow_factory: Callable[[], UnitOfWork]
    investigation_id: UUID
    root: Target

    async def runs(self) -> list[CollectorRun]:
        async with self.uow_factory() as uow:
            return await uow.collector_runs.list_by_investigation(self.investigation_id)

    async def findings(self) -> list[Finding]:
        async with self.uow_factory() as uow:
            return await uow.findings.list_by_investigation(self.investigation_id, limit=1000)

    async def targets(self) -> list[Target]:
        async with self.uow_factory() as uow:
            return await uow.targets.list_by_investigation(self.investigation_id)

    async def status(self) -> InvestigationStatus:
        async with self.uow_factory() as uow:
            investigation = await uow.investigations.get(self.investigation_id)
            assert investigation is not None
            return investigation.status


@pytest.fixture
def make_harness(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    persister: FindingPersister,
) -> Callable[..., Awaitable[Harness]]:
    async def factory(
        collectors: Sequence[type[Collector]],
        *,
        overrides: dict[str, CollectorOverride] | None = None,
        target_value: str = "example.com",
        persister_override: FindingPersister | None = None,
        correlation: CorrelationRunner | None = None,
        **execution: object,
    ) -> Harness:
        registry = CollectorRegistry()
        for cls in collectors:
            registry.register(cls)
        config = execution_config(app_config, overrides=overrides, **execution)
        clock = FakeClock()
        executor = DefaultResilientExecutor(
            InMemoryRateLimiter(), CircuitBreakerRegistry(), sleep=clock.sleep
        )
        orchestrator = InvestigationOrchestrator(
            registry=registry,
            executor=executor,
            persister=persister_override or persister,
            uow_factory=uow_factory,
            deps_factory=lambda cls: CollectorDependencies(clock=lambda: FIXED_NOW),
            config=config,
            clock=lambda: FIXED_NOW,
            correlation=correlation,
        )
        investigation = await investigation_service.create("case", None)
        root = await investigation_service.add_target(
            investigation.id, TargetCreate(type=TargetType.DOMAIN, value=target_value)
        )
        return Harness(orchestrator, investigation_service, uow_factory, investigation.id, root)

    return factory


def by_collector(runs: Sequence[CollectorRun]) -> dict[str, list[CollectorRun]]:
    grouped: dict[str, list[CollectorRun]] = {}
    for run in runs:
        grouped.setdefault(run.collector, []).append(run)
    return grouped


# ------------------------------------------------------------------------------ happy path
async def test_all_success_completes_and_persists_everything(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness(
        [make_collector("alpha", Script()), make_collector("beta", Script())],
    )

    status = await h.orchestrator.run(h.investigation_id)

    assert status is InvestigationStatus.COMPLETED
    assert await h.status() is InvestigationStatus.COMPLETED
    runs = by_collector(await h.runs())
    assert {name: [r.status for r in rs] for name, rs in runs.items()} == {
        "alpha": [STATUS.SUCCESS],
        "beta": [STATUS.SUCCESS],
    }
    assert runs["alpha"][0].findings_count == 1
    assert {f.collector for f in await h.findings()} == {"alpha", "beta"}


async def test_one_timeout_among_four_collectors_completes_with_warnings(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    collectors = [
        make_collector("fast_a", sleeping(0.05)),
        make_collector("fast_b", sleeping(0.05)),
        make_collector("slow", sleeping(30)),
        make_collector("fast_c", sleeping(0.05)),
    ]
    h = await make_harness(collectors, overrides={"slow": CollectorOverride(timeout_seconds=0.1)})

    status = await h.orchestrator.run(h.investigation_id)

    assert status is InvestigationStatus.COMPLETED_WITH_WARNINGS
    assert await h.status() is InvestigationStatus.COMPLETED_WITH_WARNINGS
    runs = {r.collector: r for r in await h.runs()}
    assert runs["slow"].status is STATUS.TIMEOUT
    assert runs["slow"].findings_count == 0
    assert [runs[n].status for n in ("fast_a", "fast_b", "fast_c")] == [STATUS.SUCCESS] * 3
    # The three healthy collectors' findings are stored despite the failure.
    assert sorted(f.collector for f in await h.findings()) == ["fast_a", "fast_b", "fast_c"]


async def test_collectors_run_in_parallel(make_harness: Callable[..., Awaitable[Harness]]) -> None:
    delay = 0.3
    collectors = [make_collector(f"par_{i}", sleeping(delay)) for i in range(4)]
    h = await make_harness(collectors)

    started = time.perf_counter()
    status = await h.orchestrator.run(h.investigation_id)
    elapsed = time.perf_counter() - started

    assert status is InvestigationStatus.COMPLETED
    assert elapsed < 4 * delay * 0.75, f"sequential execution suspected ({elapsed:.2f}s)"


async def test_semaphore_bounds_concurrency(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    running = 0
    peak = 0

    async def tracked(collector: Collector, target: Target) -> list[Finding]:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        return [observed(collector, target, target.value)]

    h = await make_harness(
        [make_collector(f"tracked_{i}", tracked) for i in range(6)], max_concurrent_collectors=2
    )

    await h.orchestrator.run(h.investigation_id)

    assert peak == 2


async def test_a_crashing_collector_does_not_stop_the_others(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness(
        [
            make_collector("crashy", Script(RuntimeError("boom"))),
            make_collector("steady", Script()),
        ]
    )

    status = await h.orchestrator.run(h.investigation_id)

    assert status is InvestigationStatus.COMPLETED_WITH_WARNINGS
    runs = {r.collector: r for r in await h.runs()}
    assert runs["crashy"].status is STATUS.ERROR
    assert runs["crashy"].error == "unexpected: RuntimeError"
    assert runs["steady"].status is STATUS.SUCCESS


async def test_no_successful_collector_fails_the_investigation(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness([make_collector("crashy", Script(RuntimeError("boom")))])

    assert await h.orchestrator.run(h.investigation_id) is InvestigationStatus.FAILED
    assert await h.status() is InvestigationStatus.FAILED


async def test_no_applicable_collector_leaves_the_investigation_as_it_was(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    """B5: nothing to run is not a failed investigation (a fresh case stays a draft)."""
    only_ips = make_collector("ips_only", Script(), targets=frozenset({TargetType.IP_ADDRESS}))
    h = await make_harness([only_ips])

    with capture_logs() as logs:
        status = await h.orchestrator.run(h.investigation_id)

    assert status is InvestigationStatus.DRAFT
    assert await h.status() is InvestigationStatus.DRAFT
    assert await h.runs() == []
    assert any(e["event"] == "investigation_run_skipped" for e in logs)
    async with h.uow_factory() as uow:
        (skipped,) = [
            e
            for e in (await uow.audit.list_by_investigation(h.investigation_id))
            if e.action == RUN_SKIPPED_ACTION
        ]
        assert skipped.details["reason"] == "no_applicable_collectors"
        assert not [
            e
            for e in await uow.audit.list_by_investigation(h.investigation_id)
            if e.action == RUN_STARTED_ACTION
        ]


@pytest.mark.parametrize(
    "previous",
    [
        InvestigationStatus.COMPLETED,
        InvestigationStatus.COMPLETED_WITH_WARNINGS,
        InvestigationStatus.FAILED,
        InvestigationStatus.DRAFT,
    ],
)
async def test_a_skipped_run_restores_the_status_the_scan_request_replaced(
    make_harness: Callable[..., Awaitable[Harness]],
    investigation_service: InvestigationService,
    previous: InvestigationStatus,
) -> None:
    h = await make_harness(
        [make_collector("ips_only", Script(), targets=frozenset({TargetType.IP_ADDRESS}))]
    )

    class Queue:
        async def enqueue_investigation(self, *_a: object, **_k: object) -> str:
            return "job"

    async with h.uow_factory() as uow:
        await uow.investigations.set_status(h.investigation_id, previous, now=FIXED_NOW)
        await uow.commit()
    await investigation_service.request_scan(
        h.investigation_id, Queue(), known_collectors=["ips_only"]
    )
    assert await h.status() is InvestigationStatus.QUEUED

    status = await h.orchestrator.run(h.investigation_id)

    assert status is previous
    assert await h.status() is previous


async def test_a_skipped_run_without_a_scan_request_falls_back_to_what_the_case_has_done(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness(
        [make_collector("ips_only", Script(), targets=frozenset({TargetType.IP_ADDRESS}))]
    )
    async with h.uow_factory() as uow:
        await uow.investigations.set_status(
            h.investigation_id, InvestigationStatus.QUEUED, now=FIXED_NOW
        )
        await uow.commit()

    assert await h.orchestrator.run(h.investigation_id) is InvestigationStatus.DRAFT
    assert await h.status() is InvestigationStatus.DRAFT


async def test_a_collector_waiting_for_its_rate_limit_does_not_hold_a_concurrency_slot(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    persister: FindingPersister,
) -> None:
    """B4 in the real orchestrator: one slot in total, and `a_waits` is stuck on its rate limit.
    `z_fast` must still run (before the fix it queued behind the sleeper for the whole hour)."""
    from app.domain import RateLimit

    class OnlyWaitsFor:
        def __init__(self, name: str) -> None:
            self.name = name

        async def acquire(self, key: str, limit: RateLimit) -> None:
            if key == self.name:
                await asyncio.sleep(3600)

    registry = CollectorRegistry()
    ran_at: list[float] = []

    async def record(collector: Collector, target: Target) -> list[Finding]:
        ran_at.append(time.monotonic())
        return []

    registry.register(make_collector("a_waits", Script()))  # registered first: scheduled first
    registry.register(make_collector("z_fast", record))
    config = execution_config(
        app_config,
        max_concurrent_collectors=1,
        overrides={"a_waits": CollectorOverride(timeout_seconds=0.6)},
    )
    orchestrator = InvestigationOrchestrator(
        registry=registry,
        executor=DefaultResilientExecutor(OnlyWaitsFor("a_waits"), CircuitBreakerRegistry()),
        persister=persister,
        uow_factory=uow_factory,
        deps_factory=lambda cls: CollectorDependencies(clock=lambda: FIXED_NOW),
        config=config,
        clock=lambda: FIXED_NOW,
    )
    investigation = await investigation_service.create("case", None)
    await investigation_service.add_target(
        investigation.id, TargetCreate(type=TargetType.DOMAIN, value="example.com")
    )

    started = time.monotonic()
    status = await orchestrator.run(investigation.id)

    runs = {r.collector: r for r in await _runs(uow_factory, investigation.id)}
    assert runs["z_fast"].status is STATUS.SUCCESS
    assert runs["a_waits"].status is STATUS.RATE_LIMITED  # gave up after its 0.6 s budget
    assert ran_at[0] - started < 0.3  # it did not wait for the sleeper to give its slot back
    assert status is InvestigationStatus.COMPLETED_WITH_WARNINGS
    assert time.monotonic() - started < 5


async def _runs(
    uow_factory: Callable[[], UnitOfWork], investigation_id: UUID
) -> list[CollectorRun]:
    async with uow_factory() as uow:
        return await uow.collector_runs.list_by_investigation(investigation_id)


# ------------------------------------------------------------------------------ correlation
class RecordingCorrelation:
    """Stands in for CorrelationService: remembers when it ran and what was stored by then."""

    def __init__(self, uow_factory: Callable[[], UnitOfWork], *, fail: bool = False) -> None:
        self._uow_factory = uow_factory
        self._fail = fail
        self.calls: list[UUID] = []
        self.findings_seen: list[int] = []
        self.status_seen: list[InvestigationStatus] = []

    async def run(self, investigation_id: UUID) -> CorrelationResult:
        self.calls.append(investigation_id)
        async with self._uow_factory() as uow:
            self.findings_seen.append(await uow.findings.count_by_investigation(investigation_id))
            investigation = await uow.investigations.get(investigation_id)
            assert investigation is not None
            self.status_seen.append(investigation.status)
        if self._fail:
            raise RuntimeError("correlation exploded")
        return CorrelationResult(relationships=[], conflicts=[])


async def test_correlation_runs_once_after_every_finding_is_stored(
    make_harness: Callable[..., Awaitable[Harness]], uow_factory: Callable[[], UnitOfWork]
) -> None:
    recorder = RecordingCorrelation(uow_factory)
    h = await make_harness(
        [make_collector("alpha", Script()), make_collector("beta", Script())],
        correlation=recorder,
    )

    status = await h.orchestrator.run(h.investigation_id)

    assert status is InvestigationStatus.COMPLETED
    assert recorder.calls == [h.investigation_id]
    assert recorder.findings_seen == [2]  # both collectors' findings were already persisted
    assert recorder.status_seen == [InvestigationStatus.RUNNING]  # before the final status


async def test_a_failing_correlation_never_changes_the_outcome(
    make_harness: Callable[..., Awaitable[Harness]], uow_factory: Callable[[], UnitOfWork]
) -> None:
    recorder = RecordingCorrelation(uow_factory, fail=True)
    h = await make_harness([make_collector("alpha", Script())], correlation=recorder)

    with capture_logs() as logs:
        status = await h.orchestrator.run(h.investigation_id)

    assert status is InvestigationStatus.COMPLETED
    assert await h.status() is InvestigationStatus.COMPLETED
    assert next(e for e in logs if e["event"] == "correlation_failed")["error"] == "RuntimeError"
    assert len(await h.findings()) == 1  # nothing lost


async def test_correlation_is_skipped_when_no_collector_produced_findings(
    make_harness: Callable[..., Awaitable[Harness]], uow_factory: Callable[[], UnitOfWork]
) -> None:
    recorder = RecordingCorrelation(uow_factory)
    h = await make_harness(
        [make_collector("crashy", Script(RuntimeError("boom")))], correlation=recorder
    )

    assert await h.orchestrator.run(h.investigation_id) is InvestigationStatus.FAILED
    assert recorder.calls == []


# ------------------------------------------------------------------------------ api keys
async def test_collector_without_api_key_is_skipped(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    keyed_script = Script()
    h = await make_harness(
        [
            make_collector("keyed", keyed_script, key_env="FAKE_API_KEY"),
            make_collector("free", Script()),
        ]
    )

    status = await h.orchestrator.run(h.investigation_id)

    assert status is InvestigationStatus.COMPLETED_WITH_WARNINGS
    runs = {r.collector: r for r in await h.runs()}
    assert runs["keyed"].status is STATUS.SKIPPED
    assert runs["keyed"].error == "missing_api_key"
    assert keyed_script.calls == 0
    assert runs["free"].status is STATUS.SUCCESS


# ------------------------------------------------------------------------------ selection
async def test_only_restricts_the_collectors(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness([make_collector("alpha", Script()), make_collector("beta", Script())])

    await h.orchestrator.run(h.investigation_id, only=["beta"])

    assert [r.collector for r in await h.runs()] == ["beta"]


async def test_unknown_collector_in_only_is_rejected_before_anything_runs(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness([make_collector("alpha", Script())])

    with pytest.raises(KeyError, match="nope"):
        await h.orchestrator.run(h.investigation_id, only=["nope"])
    assert await h.status() is InvestigationStatus.DRAFT


async def test_disabled_collector_is_not_run(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness(
        [make_collector("alpha", Script()), make_collector("off", Script())],
        overrides={"off": CollectorOverride(enabled=False)},
    )

    await h.orchestrator.run(h.investigation_id)

    assert [r.collector for r in await h.runs()] == ["alpha"]


async def test_unknown_investigation(make_harness: Callable[..., Awaitable[Harness]]) -> None:
    h = await make_harness([make_collector("alpha", Script())])
    with pytest.raises(InvestigationNotFoundError):
        await h.orchestrator.run(UUID(int=1))


async def test_closed_investigation_cannot_run(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness([make_collector("alpha", Script())])
    await h.service.close(h.investigation_id)

    with pytest.raises(InvestigationClosedError):
        await h.orchestrator.run(h.investigation_id)
    assert await h.runs() == []


# -------------------------------------------------------------------------------- pivots
def chain_collector() -> type[Collector]:
    """example.com -> sub.example.com -> sub.sub.example.com ..."""

    async def behavior(collector: Collector, target: Target) -> list[Finding]:
        return [observed(collector, target, f"sub.{target.value}")]

    return make_collector("chain", behavior)


async def test_pivot_creates_child_targets_up_to_max_depth(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness([chain_collector()], max_pivot_depth=2)

    await h.orchestrator.run(h.investigation_id)

    targets = await h.targets()
    assert [(t.value, t.pivot_depth) for t in targets] == [
        ("example.com", 0),
        ("sub.example.com", 1),
        ("sub.sub.example.com", 2),
    ]
    assert targets[1].parent_target_id == targets[0].id
    assert targets[2].parent_target_id == targets[1].id
    assert {r.target_id for r in await h.runs()} == {t.id for t in targets}
    # The deepest target was investigated but produced no further child.
    assert len(await h.findings()) == 3


async def test_pivot_depth_zero_never_creates_targets(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness([chain_collector()], max_pivot_depth=0)

    await h.orchestrator.run(h.investigation_id)

    assert len(await h.targets()) == 1


async def test_pivot_only_for_configured_finding_types(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    emits = emitting([(FindingType.SUBDOMAIN, "www.example.com"), (FindingType.DOMAIN, "b.org")])
    h = await make_harness(
        [
            make_collector(
                "mixed", emits, types=frozenset({FindingType.SUBDOMAIN, FindingType.DOMAIN})
            )
        ],
        pivot_finding_types=[FindingType.DOMAIN],
    )

    await h.orchestrator.run(h.investigation_id)

    assert [t.value for t in await h.targets()] == ["example.com", "b.org"]


async def test_pivot_does_not_duplicate_known_targets(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    emits = emitting(
        [
            (FindingType.DOMAIN, "EXAMPLE.com"),  # the root target itself, other casing
            (FindingType.DOMAIN, "new.example.com"),
            (FindingType.DOMAIN, "new.example.com"),  # repeated in the same result
        ]
    )
    same = emitting([(FindingType.DOMAIN, "new.example.com")])  # a second collector, same value
    h = await make_harness(
        [make_collector("first", emits), make_collector("second", same)], max_pivot_depth=1
    )

    await h.orchestrator.run(h.investigation_id)

    assert sorted(t.value for t in await h.targets()) == ["example.com", "new.example.com"]


async def test_child_targets_are_investigated_only_by_collectors_that_support_them(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    ip_seen = emitting([(FindingType.IP_ADDRESS, "192.0.2.10")])
    ip_only_script = Script()
    h = await make_harness(
        [
            make_collector("resolver", ip_seen, types=frozenset({FindingType.IP_ADDRESS})),
            make_collector(
                "ip_lookup",
                emitting([(FindingType.DOMAIN, "ptr.example.com")]),
                targets=frozenset({TargetType.IP_ADDRESS}),
            ),
            make_collector("ip_probe", ip_only_script, targets=frozenset({TargetType.IP_ADDRESS})),
        ],
        pivot_finding_types=[FindingType.IP_ADDRESS, FindingType.DOMAIN],
    )

    await h.orchestrator.run(h.investigation_id)

    targets = {t.value: t for t in await h.targets()}
    assert set(targets) == {"example.com", "192.0.2.10"}  # ptr.example.com is depth 2 > max 1
    assert targets["192.0.2.10"].type is TargetType.IP_ADDRESS
    ran_on_ip = {r.collector for r in await h.runs() if r.target_id == targets["192.0.2.10"].id}
    assert ran_on_ip == {"ip_lookup", "ip_probe"}


async def test_failed_collector_does_not_pivot(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    async def partial_then_fail(collector: Collector, target: Target) -> list[Finding]:
        raise RuntimeError("no findings are trusted from a failed run")

    h = await make_harness([make_collector("bad", partial_then_fail)])

    await h.orchestrator.run(h.investigation_id)

    assert len(await h.targets()) == 1


# ---------------------------------------------------------------------------------- limits
async def test_findings_are_capped_per_collector(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    many = emitting([(FindingType.IP_ADDRESS, f"192.0.2.{i}") for i in range(1, 6)])
    h = await make_harness(
        [make_collector("many", many, types=frozenset({FindingType.IP_ADDRESS}))],
        max_findings_per_collector=2,
        max_pivot_depth=0,
    )

    with capture_logs() as logs:
        await h.orchestrator.run(h.investigation_id)

    assert sorted(f.value for f in await h.findings()) == ["192.0.2.1", "192.0.2.2"]
    assert (await h.runs())[0].findings_count == 2
    assert any(entry["event"] == "collector_findings_truncated" for entry in logs)


class FlakyPersister(FindingPersister):
    """Fails whenever findings are stored (the run record alone still succeeds)."""

    async def persist(self, outcome: CollectorOutcome, sources: Sequence[Source]) -> int:
        if outcome.findings:
            raise PersistenceError("disk on fire")
        return await super().persist(outcome, sources)


async def test_persistence_failure_degrades_one_collector_only(
    make_harness: Callable[..., Awaitable[Harness]],
    uow_factory: Callable[[], UnitOfWork],
    app_config: AppConfig,
) -> None:
    flaky = FlakyPersister(uow_factory, app_config.settings.evidence, clock=lambda: FIXED_NOW)
    h = await make_harness(
        [make_collector("alpha", Script()), make_collector("empty", emitting([]))],
        persister_override=flaky,
    )

    status = await h.orchestrator.run(h.investigation_id)

    runs = {r.collector: r for r in await h.runs()}
    assert runs["alpha"].status is STATUS.ERROR
    assert runs["alpha"].error is not None
    assert runs["alpha"].error.startswith("persistence_failed")
    assert runs["alpha"].findings_count == 0
    assert runs["empty"].status is STATUS.SUCCESS
    assert await h.findings() == []
    assert status is InvestigationStatus.COMPLETED_WITH_WARNINGS


# ------------------------------------------------------------------------------- timeouts
async def test_investigation_timeout_keeps_finished_work(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness(
        [make_collector("quick", Script()), make_collector("endless", sleeping(60))],
        overrides={"endless": CollectorOverride(timeout_seconds=120)},
        investigation_timeout_seconds=0.3,
    )

    status = await h.orchestrator.run(h.investigation_id)

    assert status is InvestigationStatus.COMPLETED_WITH_WARNINGS
    assert [r.collector for r in await h.runs()] == ["quick"]
    assert [f.collector for f in await h.findings()] == ["quick"]


async def test_investigation_timeout_without_results_fails(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness(
        [make_collector("endless", sleeping(60))],
        overrides={"endless": CollectorOverride(timeout_seconds=120)},
        investigation_timeout_seconds=0.2,
    )

    assert await h.orchestrator.run(h.investigation_id) is InvestigationStatus.FAILED


async def test_cancellation_marks_the_investigation_failed_and_propagates(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    started = asyncio.Event()

    async def endless(collector: Collector, target: Target) -> list[Finding]:
        started.set()
        await asyncio.sleep(60)
        return []

    h = await make_harness(
        [make_collector("endless", endless)],
        overrides={"endless": CollectorOverride(timeout_seconds=120)},
    )
    task = asyncio.create_task(h.orchestrator.run(h.investigation_id))
    await started.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await h.status() is InvestigationStatus.FAILED


async def test_closing_during_a_run_is_not_overwritten(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    async def closes_the_case(collector: Collector, target: Target) -> list[Finding]:
        await h.service.close(h.investigation_id)
        return [observed(collector, target, target.value)]

    h = await make_harness([make_collector("closer", closes_the_case)])

    status = await h.orchestrator.run(h.investigation_id)

    assert await h.status() is InvestigationStatus.CLOSED
    # The persister refuses writes to a closed investigation: the run is reported as an error.
    assert status is InvestigationStatus.FAILED


# --------------------------------------------------------------------------- audit & logs
async def test_run_is_audited_and_logged(make_harness: Callable[..., Awaitable[Harness]]) -> None:
    h = await make_harness([make_collector("alpha", Script()), make_collector("beta", Script())])

    with capture_logs() as logs:
        await h.orchestrator.run(h.investigation_id)

    async with h.uow_factory() as uow:
        events = await uow.audit.list_by_investigation(h.investigation_id)
    actions = {e.action: e for e in events}
    assert actions[RUN_STARTED_ACTION].details == {"collectors": ["alpha", "beta"]}
    assert actions[RUN_FINISHED_ACTION].details["status"] == "completed"

    runs = [entry for entry in logs if entry["event"] == "collector_run"]
    assert sorted(entry["collector"] for entry in runs) == ["alpha", "beta"]
    for entry in runs:  # SPECS.md §23 fields
        assert {"status", "duration_seconds", "number_of_findings", "error", "attempts"} <= set(
            entry
        )
        assert entry["status"] == "success"
        assert entry["number_of_findings"] == 1
    assert any(entry["event"] == "investigation_finished" for entry in logs)


# ----------------------------------------------------------------------------- progress
async def test_progress_after_a_run_lists_every_pair(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness(
        [make_collector("alpha", Script()), make_collector("beta", Script(RuntimeError("x")))]
    )
    await h.orchestrator.run(h.investigation_id)

    progress = await h.orchestrator.progress(h.investigation_id)

    assert [(p.collector, p.status, p.findings) for p in progress] == [
        ("alpha", STATUS.SUCCESS, 1),
        ("beta", STATUS.ERROR, 0),
    ]
    assert all(p.target_id == h.root.id for p in progress)
    assert all(p.duration_seconds is not None for p in progress)


async def test_progress_while_running_shows_unfinished_pairs_as_pending(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    # The in-memory SQLite test database shares ONE connection, so the snapshot is taken from
    # inside the slow collector, when the orchestrator itself is idle (quick is persisted).
    quick_done = asyncio.Event()
    snapshot: dict[str, CollectorRunStatus] = {}

    async def quick(collector: Collector, target: Target) -> list[Finding]:
        quick_done.set()
        return [observed(collector, target, target.value)]

    async def slow(collector: Collector, target: Target) -> list[Finding]:
        await quick_done.wait()
        await asyncio.sleep(0.2)  # let quick's findings be persisted
        for entry in await h.orchestrator.progress(h.investigation_id):
            snapshot[entry.collector] = entry.status
        return [observed(collector, target, target.value)]

    h = await make_harness([make_collector("quick", quick), make_collector("slow", slow)])

    await h.orchestrator.run(h.investigation_id)

    assert snapshot == {"quick": STATUS.SUCCESS, "slow": STATUS.PENDING}
    final = {p.collector: p.status for p in await h.orchestrator.progress(h.investigation_id)}
    assert final == {"quick": STATUS.SUCCESS, "slow": STATUS.SUCCESS}


async def test_progress_of_an_idle_investigation_is_empty(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness([make_collector("alpha", Script())])
    assert await h.orchestrator.progress(h.investigation_id) == []


async def test_progress_unknown_investigation(
    make_harness: Callable[..., Awaitable[Harness]],
) -> None:
    h = await make_harness([make_collector("alpha", Script())])
    with pytest.raises(InvestigationNotFoundError):
        await h.orchestrator.progress(UUID(int=2))


# ------------------------------------------------------------------------ pure function
def _outcome(status: CollectorRunStatus) -> CollectorOutcome:
    return CollectorOutcome(collector="x", target_id=UUID(int=0), status=status)


@pytest.mark.parametrize(
    ("statuses", "interrupted", "expected"),
    [
        ([STATUS.SUCCESS, STATUS.SUCCESS], False, InvestigationStatus.COMPLETED),
        ([STATUS.SUCCESS, STATUS.TIMEOUT], False, InvestigationStatus.COMPLETED_WITH_WARNINGS),
        ([STATUS.SUCCESS, STATUS.SKIPPED], False, InvestigationStatus.COMPLETED_WITH_WARNINGS),
        ([STATUS.SUCCESS, STATUS.CIRCUIT_OPEN], False, InvestigationStatus.COMPLETED_WITH_WARNINGS),
        ([STATUS.TIMEOUT, STATUS.ERROR], False, InvestigationStatus.FAILED),
        ([STATUS.SKIPPED], False, InvestigationStatus.FAILED),
        ([], False, InvestigationStatus.FAILED),
        ([STATUS.SUCCESS], True, InvestigationStatus.COMPLETED_WITH_WARNINGS),
        ([], True, InvestigationStatus.FAILED),
    ],
)
def test_compute_final_status(
    statuses: list[CollectorRunStatus], interrupted: bool, expected: InvestigationStatus
) -> None:
    outcomes = [_outcome(s) for s in statuses]
    assert compute_final_status(outcomes, interrupted=interrupted) is expected
