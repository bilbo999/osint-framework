"""InvestigationOrchestrator: runs every enabled collector on every target, in parallel.

* One asyncio task per (collector, target) inside a single `TaskGroup`; a global semaphore
  (`execution.max_concurrent_collectors`) bounds concurrent network work.
* A collector failure never stops the investigation: each task wraps everything and never
  raises (a raising task would make the TaskGroup cancel its siblings).
* Findings are persisted per collector by `FindingPersister` (collectors never write).
* Pivots: findings of `execution.pivot_finding_types` become child targets while
  `pivot_depth < execution.max_pivot_depth`, without duplicating known `(type, value)` pairs.
* Final status: all SUCCESS -> COMPLETED; some SUCCESS -> COMPLETED_WITH_WARNINGS;
  none -> FAILED (see `compute_final_status`).

Correlation (Phase 5) runs once the collectors are done and their findings are stored; a failing
correlation is logged and never changes the investigation status. Scoring (Phase 7) follows, always
in this order: confidence (findings, relationships, entities) and then the Exposure Score, which is
built from those stored confidences; so a failing confidence step also skips the exposure.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

import structlog

from app.collectors.base import Collector
from app.collectors.registry import CollectorRegistry, DependencyFactory
from app.collectors.resilience import CollectorOutcome, ResilientExecutor
from app.core import metrics
from app.core.config import AppConfig
from app.db.uow import UnitOfWork
from app.domain.enums import CollectorRunStatus, FindingType, InvestigationStatus, TargetType
from app.domain.finding import Finding
from app.domain.records import AuditEvent
from app.domain.target import Target
from app.scoring.confidence import ConfidenceRunner
from app.scoring.exposure import ExposureRunner
from app.services.correlation import CorrelationRunner
from app.services.errors import InvestigationClosedError, InvestigationNotFoundError
from app.services.persistence import FindingPersister

log = structlog.get_logger(__name__)

RUN_STARTED_ACTION = "investigation.run_started"
RUN_FINISHED_ACTION = "investigation.run_finished"
PERSISTENCE_FAILED = "persistence_failed"
ORCHESTRATOR_ERROR = "orchestrator_error"

#: Finding types that can seed a new target, and the target type they become.
PIVOT_TARGET_TYPES: dict[FindingType, TargetType] = {
    FindingType.DOMAIN: TargetType.DOMAIN,
    FindingType.SUBDOMAIN: TargetType.DOMAIN,
    FindingType.IP_ADDRESS: TargetType.IP_ADDRESS,
    FindingType.EMAIL: TargetType.EMAIL,
    FindingType.USERNAME: TargetType.USERNAME,
    FindingType.PHONE: TargetType.PHONE,
    FindingType.URL: TargetType.URL,
}


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class CollectorProgress:
    """One row of the progress bar (SPECS.md §22). PENDING = not finished (queued or running)."""

    collector: str
    target_id: UUID
    status: CollectorRunStatus
    findings: int
    duration_seconds: float | None


class InvestigationRunner(Protocol):
    """What the job queues need from the orchestrator."""

    async def run(
        self, investigation_id: UUID, only: Sequence[str] | None = None
    ) -> InvestigationStatus: ...


def compute_final_status(
    outcomes: Sequence[CollectorOutcome], *, interrupted: bool = False
) -> InvestigationStatus:
    """Investigation status from the collector outcomes.

    `interrupted` (the investigation timed out) never yields COMPLETED: whatever did not
    finish counts as a warning.
    """
    successes = sum(1 for o in outcomes if o.status is CollectorRunStatus.SUCCESS)
    if successes == 0:
        return InvestigationStatus.FAILED
    if interrupted or successes < len(outcomes):
        return InvestigationStatus.COMPLETED_WITH_WARNINGS
    return InvestigationStatus.COMPLETED


@dataclass(slots=True)
class _RunState:
    investigation_id: UUID
    collectors: list[Collector]
    semaphore: asyncio.Semaphore
    persist_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    known_targets: set[tuple[TargetType, str]] = field(default_factory=set)
    outcomes: list[CollectorOutcome] = field(default_factory=list)
    task_group: asyncio.TaskGroup | None = None


def _target_key(target_type: TargetType, value: str) -> tuple[TargetType, str]:
    # Pivot values come from normalized findings; casefold also unifies hand-typed targets.
    return target_type, value.strip().casefold()


class InvestigationOrchestrator:
    def __init__(
        self,
        registry: CollectorRegistry,
        executor: ResilientExecutor,
        persister: FindingPersister,
        uow_factory: Callable[[], UnitOfWork],
        deps_factory: DependencyFactory,
        config: AppConfig,
        clock: Callable[[], datetime] = _utc_now,
        correlation: CorrelationRunner | None = None,
        confidence: ConfidenceRunner | None = None,
        exposure: ExposureRunner | None = None,
    ) -> None:
        self._registry = registry
        self._executor = executor
        self._persister = persister
        self._uow_factory = uow_factory
        self._deps_factory = deps_factory
        self._config = config
        self._clock = clock
        self._correlation = correlation
        self._confidence = confidence
        self._exposure = exposure

    # ------------------------------------------------------------------------------- run
    async def run(
        self, investigation_id: UUID, only: Sequence[str] | None = None
    ) -> InvestigationStatus:
        """Execute the investigation and return its final status.

        Raises InvestigationNotFoundError / InvestigationClosedError before touching anything,
        and KeyError for unknown names in `only`. Once started, collector failures only
        change the status; cancellation propagates after marking the investigation FAILED.
        """
        async with self._uow_factory() as uow:
            investigation = await uow.investigations.get(investigation_id)
            if investigation is None:
                raise InvestigationNotFoundError(investigation_id)
            if investigation.status is InvestigationStatus.CLOSED:
                raise InvestigationClosedError(investigation_id)
            targets = await uow.targets.list_by_investigation(investigation_id)
        collectors = self._registry.build_enabled(
            self._config.collectors, self._deps_factory, only=only
        )

        execution = self._config.settings.execution
        state = _RunState(
            investigation_id=investigation_id,
            collectors=collectors,
            semaphore=asyncio.Semaphore(execution.max_concurrent_collectors),
            known_targets={_target_key(t.type, t.value) for t in targets},
        )
        with structlog.contextvars.bound_contextvars(investigation_id=str(investigation_id)):
            await self._mark_started(state)
            log.info("investigation_started", collectors=len(collectors), targets=len(targets))
            interrupted = False
            try:
                try:
                    async with (
                        asyncio.timeout(execution.investigation_timeout_seconds),
                        asyncio.TaskGroup() as group,
                    ):
                        state.task_group = group
                        for target in targets:
                            self._schedule(state, target)
                except TimeoutError:
                    interrupted = True
                    log.warning(
                        "investigation_timeout", seconds=execution.investigation_timeout_seconds
                    )
                await self._correlate(state)
                await self._score(state)
            except asyncio.CancelledError:
                await asyncio.shield(self._finish(state, InvestigationStatus.FAILED))
                raise
            except Exception:
                log.exception("investigation_crashed")
                await asyncio.shield(self._finish(state, InvestigationStatus.FAILED))
                raise
            finally:
                state.task_group = None

            status = compute_final_status(state.outcomes, interrupted=interrupted)
            await self._finish(state, status)
            return status

    async def _correlate(self, state: _RunState) -> None:
        """Entity resolution + correlation over everything stored so far. Best effort: the
        findings are already safe in the database, so a failure here only costs the analysis."""
        if self._correlation is None or not any(
            o.status is CollectorRunStatus.SUCCESS and o.findings for o in state.outcomes
        ):
            return
        try:
            await self._correlation.run(state.investigation_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("correlation_failed", error=type(exc).__name__, detail=str(exc))

    async def _score(self, state: _RunState) -> None:
        """Confidence, then Exposure Score (that order: the score reads the stored confidences).
        Best effort like the correlation: the findings are already safe, so a failure only
        costs the score. Needs at least one collector that succeeded: with none, an exposure of
        0 would only mean "we could not look", not "nothing is exposed"."""
        if self._confidence is None and self._exposure is None:
            return
        if not any(o.status is CollectorRunStatus.SUCCESS for o in state.outcomes):
            return
        try:
            if self._confidence is not None:
                await self._confidence.run(state.investigation_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("confidence_failed", error=type(exc).__name__, detail=str(exc))
            return
        try:
            if self._exposure is not None:
                await self._exposure.run(state.investigation_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("exposure_failed", error=type(exc).__name__, detail=str(exc))

    def _schedule(self, state: _RunState, target: Target) -> None:
        group = state.task_group
        if group is None:  # pragma: no cover - only reachable if used outside run()
            raise RuntimeError("scheduling outside of an active run")
        for collector in state.collectors:
            if collector.supports(target):
                group.create_task(
                    self._process(state, collector, target), name=f"{collector.name}:{target.id}"
                )

    async def _process(self, state: _RunState, collector: Collector, target: Target) -> None:
        """One (collector, target) unit of work. Never raises (except on cancellation)."""
        recorded = False
        with structlog.contextvars.bound_contextvars(
            collector=collector.name, target=str(target.id), target_type=target.type.value
        ):
            try:
                async with state.semaphore:
                    outcome = await self._executor.run(collector, target)
                outcome = self._cap_findings(outcome)
                outcome = await self._persist(state, collector, outcome)
                self._record(outcome)
                state.outcomes.append(outcome)
                recorded = True
                if outcome.status is CollectorRunStatus.SUCCESS:
                    await self._pivot(state, target, outcome.findings)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("collector_task_failed")
                if not recorded:
                    failed = CollectorOutcome(
                        collector=collector.name,
                        target_id=target.id,
                        status=CollectorRunStatus.ERROR,
                        error=f"{ORCHESTRATOR_ERROR}: {type(exc).__name__}",
                    )
                    self._record(failed)
                    state.outcomes.append(failed)

    # ------------------------------------------------------------------------ persistence
    def _cap_findings(self, outcome: CollectorOutcome) -> CollectorOutcome:
        cap = self._config.settings.execution.max_findings_per_collector
        if len(outcome.findings) <= cap:
            return outcome
        log.warning("collector_findings_truncated", returned=len(outcome.findings), kept=cap)
        return replace(outcome, findings=outcome.findings[:cap])

    async def _persist(
        self, state: _RunState, collector: Collector, outcome: CollectorOutcome
    ) -> CollectorOutcome:
        """Store the outcome. If that fails the collector is reported as ERROR (and the run
        is recorded without findings) instead of aborting the investigation."""
        meta = collector.metadata()
        sources = [meta.source, *meta.additional_sources]
        # Serialized: one writer at a time keeps ordering deterministic and the pool small.
        async with state.persist_lock:
            try:
                await self._persister.persist(outcome, sources)
                return outcome
            except Exception as exc:
                log.error("collector_persist_failed", error=type(exc).__name__, detail=str(exc))
            degraded = replace(
                outcome,
                status=CollectorRunStatus.ERROR,
                findings=[],
                error=f"{PERSISTENCE_FAILED}: findings discarded",
            )
            try:
                await self._persister.persist(degraded, sources)
            except Exception as exc:
                log.error("collector_run_persist_failed", error=type(exc).__name__)
            return degraded

    @staticmethod
    def _record(outcome: CollectorOutcome) -> None:
        """The `collector_run` event (SPECS.md §23) and its metrics. No payloads, no secrets."""
        metrics.observe_collector_run(
            outcome.collector, outcome.status, len(outcome.findings), outcome.duration_seconds
        )
        log.info(
            "collector_run",
            collector=outcome.collector,
            status=outcome.status.value,
            attempts=outcome.attempts,
            duration_seconds=round(outcome.duration_seconds, 3),
            number_of_findings=len(outcome.findings),
            error=outcome.error,
        )

    # ---------------------------------------------------------------------------- pivots
    async def _pivot(self, state: _RunState, parent: Target, findings: Sequence[Finding]) -> None:
        execution = self._config.settings.execution
        if parent.pivot_depth >= execution.max_pivot_depth:
            return
        pivot_types = set(execution.pivot_finding_types)
        children: list[Target] = []
        for finding in findings:
            target_type = PIVOT_TARGET_TYPES.get(finding.type)
            if target_type is None or finding.type not in pivot_types:
                continue
            key = _target_key(target_type, finding.normalized_value)
            if key in state.known_targets:
                continue
            try:
                child = Target(
                    investigation_id=state.investigation_id,
                    type=target_type,
                    value=finding.normalized_value,
                    parent_target_id=parent.id,
                    pivot_depth=parent.pivot_depth + 1,
                    created_at=self._clock(),
                )
            except ValueError:
                log.warning("pivot_skipped_invalid_value", finding_type=finding.type.value)
                continue
            state.known_targets.add(key)  # claimed before any await: tasks cannot race on it
            children.append(child)
        if not children:
            return
        async with state.persist_lock, self._uow_factory() as uow:
            for child in children:
                await uow.targets.add(child)
            await uow.commit()
        log.info("pivot_targets_created", count=len(children), depth=parent.pivot_depth + 1)
        for child in children:
            self._schedule(state, child)

    # ----------------------------------------------------------------------------- status
    async def _mark_started(self, state: _RunState) -> None:
        now = self._clock()
        async with self._uow_factory() as uow:
            await uow.investigations.set_status(
                state.investigation_id, InvestigationStatus.RUNNING, now=now
            )
            await uow.audit.add(
                AuditEvent(
                    investigation_id=state.investigation_id,
                    action=RUN_STARTED_ACTION,
                    entity_type="investigation",
                    entity_id=state.investigation_id,
                    details={"collectors": [c.name for c in state.collectors]},
                    created_at=now,
                )
            )
            await uow.commit()

    async def _finish(self, state: _RunState, status: InvestigationStatus) -> None:
        """Store the final status unless the investigation was closed in the meantime."""
        now = self._clock()
        counts: dict[str, int] = {}
        for outcome in state.outcomes:
            counts[outcome.status.value] = counts.get(outcome.status.value, 0) + 1
        async with self._uow_factory() as uow:
            current = await uow.investigations.get(state.investigation_id)
            if current is not None and current.status is not InvestigationStatus.CLOSED:
                await uow.investigations.set_status(state.investigation_id, status, now=now)
            if current is not None:
                await uow.audit.add(
                    AuditEvent(
                        investigation_id=state.investigation_id,
                        action=RUN_FINISHED_ACTION,
                        entity_type="investigation",
                        entity_id=state.investigation_id,
                        details={"status": status.value, "runs": dict(counts)},
                        created_at=now,
                    )
                )
            await uow.commit()
        metrics.observe_investigation(status)
        log.info("investigation_finished", status=status.value, runs=counts)

    # -------------------------------------------------------------------------- progress
    async def progress(self, investigation_id: UUID) -> list[CollectorProgress]:
        """One entry per (collector, target): the latest persisted run, plus PENDING entries
        for planned pairs that have not finished while the investigation is queued/running.
        Reads only the database, so any process (API or worker) can answer it."""
        async with self._uow_factory() as uow:
            investigation = await uow.investigations.get(investigation_id)
            if investigation is None:
                raise InvestigationNotFoundError(investigation_id)
            targets = await uow.targets.list_by_investigation(investigation_id)
            runs = await uow.collector_runs.list_by_investigation(investigation_id)
            started = await uow.audit.latest_by_action(investigation_id, RUN_STARTED_ACTION)

        latest = {(run.collector, run.target_id): run for run in runs}  # ordered by created_at
        entries = [
            CollectorProgress(
                r.collector, r.target_id, r.status, r.findings_count, r.duration_seconds
            )
            for r in latest.values()
        ]
        if investigation.status in {InvestigationStatus.QUEUED, InvestigationStatus.RUNNING}:
            planned = self._planned_collectors(started)
            for name in planned:
                collector_cls = self._registry.get(name)
                for target in targets:
                    if target.type in collector_cls.supported_targets and (
                        (name, target.id) not in latest
                    ):
                        entries.append(
                            CollectorProgress(name, target.id, CollectorRunStatus.PENDING, 0, None)
                        )
        order = {t.id: index for index, t in enumerate(targets)}
        entries.sort(key=lambda e: (e.collector, order.get(e.target_id, len(order))))
        return entries

    def _planned_collectors(self, started: AuditEvent | None) -> list[str]:
        names = started.details.get("collectors") if started else None
        if isinstance(names, list):
            return [n for n in names if isinstance(n, str) and n in self._registry]
        return [
            cls.name
            for cls in self._registry.classes()
            if self._config.collectors.resolve(cls.name).enabled
        ]
