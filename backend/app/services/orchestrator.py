"""InvestigationOrchestrator: runs every enabled collector on every target, in parallel.

* One asyncio task per (collector, target) inside a single `TaskGroup`; a global semaphore
  (`execution.max_concurrent_collectors`) bounds concurrent network work.
* A collector failure never stops the investigation: each task wraps everything and never
  raises (a raising task would make the TaskGroup cancel its siblings).
* Findings are persisted per collector by `FindingPersister` (collectors never write).
* Pivots: findings of `execution.pivot_finding_types` become child targets while
  `pivot_depth < execution.max_pivot_depth`, without duplicating known `(type, value)` pairs.
* Final status: all SUCCESS -> COMPLETED; some SUCCESS -> COMPLETED_WITH_WARNINGS;
  none -> FAILED (see `compute_final_status`). A run in which no collector applies to any target
  never starts: the status the scan request replaced is put back (`_skip_run`).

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
from app.core.config import AppConfig, CollectorsConfig
from app.db.uow import UnitOfWork
from app.domain.enums import CollectorRunStatus, FindingType, InvestigationStatus, TargetType
from app.domain.errors import InvestigationClosedError, InvestigationNotFoundError
from app.domain.finding import Finding
from app.domain.records import AuditEvent
from app.domain.target import Target
from app.scoring.confidence import ConfidenceRunner
from app.scoring.exposure import ExposureRunner
from app.services.correlation import CorrelationRunner
from app.services.persistence import FindingPersister
from app.services.progress import RUN_STARTED_ACTION as RUN_STARTED_ACTION
from app.services.progress import SCAN_REQUESTED_ACTION, CollectorProgress, ProgressService

log = structlog.get_logger(__name__)

RUN_FINISHED_ACTION = "investigation.run_finished"
RUN_SKIPPED_ACTION = "investigation.run_skipped"
NO_APPLICABLE_COLLECTORS = "no_applicable_collectors"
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


def _is_excluded_domain(domain: str, excluded: Sequence[str]) -> bool:
    """True for an excluded domain or any subdomain of it (`mail.gmail.com`)."""
    host = domain.lower().rstrip(".")
    return any(host == d or host.endswith(f".{d}") for d in excluded)


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class CollectorRuntime:
    """Collector settings in force for one run: collectors.yaml with the admin overrides merged
    over it, and the dependency factory that also knows the API keys saved from the UI."""

    config: CollectorsConfig
    deps_factory: DependencyFactory


class CollectorRuntimeProvider(Protocol):
    async def load(self) -> CollectorRuntime: ...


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
        runtime: CollectorRuntimeProvider | None = None,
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
        self._runtime = runtime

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
        collectors_config, deps_factory = self._config.collectors, self._deps_factory
        if self._runtime is not None:  # admin overrides and UI-saved API keys (Phase 8)
            runtime = await self._runtime.load()
            collectors_config, deps_factory = runtime.config, runtime.deps_factory
        collectors = self._registry.build_enabled(collectors_config, deps_factory, only=only)
        if not any(c.supports(t) for c in collectors for t in targets):
            # Nothing would run (collectors disabled, or none supports a target): that is not a
            # failed investigation, so its status is left as it was before the scan was asked.
            return await self._skip_run(investigation_id)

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

    async def _skip_run(self, investigation_id: UUID) -> InvestigationStatus:
        """No (collector, target) pair applies. Puts back the status the scan request replaced
        (QUEUED) and records why; returns the resulting status."""
        now = self._clock()
        async with self._uow_factory() as uow:
            investigation = await uow.investigations.get(investigation_id)
            if investigation is None:
                raise InvestigationNotFoundError(investigation_id)
            status = investigation.status
            if status is InvestigationStatus.QUEUED:
                status = await self._status_before_scan(uow, investigation_id)
                await uow.investigations.set_status(investigation_id, status, now=now)
            await uow.audit.add(
                AuditEvent(
                    investigation_id=investigation_id,
                    action=RUN_SKIPPED_ACTION,
                    entity_type="investigation",
                    entity_id=investigation_id,
                    details={"reason": NO_APPLICABLE_COLLECTORS, "status": status.value},
                    created_at=now,
                )
            )
            await uow.commit()
        log.warning("investigation_run_skipped", reason=NO_APPLICABLE_COLLECTORS)
        return status

    @staticmethod
    async def _status_before_scan(uow: UnitOfWork, investigation_id: UUID) -> InvestigationStatus:
        """The status recorded by the latest scan request; for a case that never had one, COMPLETED
        if it has run before and DRAFT if not (the same rule as reopening a closed case)."""
        requested = await uow.audit.latest_by_action(investigation_id, SCAN_REQUESTED_ACTION)
        recorded = requested.details.get("previous_status") if requested else None
        if isinstance(recorded, str):
            try:
                previous = InvestigationStatus(recorded)
            except ValueError:
                previous = None
            if previous is not None and previous not in {
                InvestigationStatus.QUEUED,
                InvestigationStatus.RUNNING,
            }:
                return previous
        ran = await uow.collector_runs.list_by_investigation(investigation_id)
        return InvestigationStatus.COMPLETED if ran else InvestigationStatus.DRAFT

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
            log.error("correlation_failed", error=type(exc).__name__)

    async def _score(self, state: _RunState) -> None:
        """Confidence, then Exposure Score (that order: the score reads the stored confidences).
        Best effort like the correlation: the findings are already safe, so a failure only
        costs the score. Needs at least one collector that succeeded: with none, an exposure of
        0 would only mean "we could not look", not "nothing is exposed"."""
        if self._confidence is None and self._exposure is None:
            return
        if not any(o.status is CollectorRunStatus.SUCCESS for o in state.outcomes):
            return
        reference_at = self._clock()  # ONE instant for freshness and the score (ADR-029 (8))
        try:
            if self._confidence is not None:
                await self._confidence.run(state.investigation_id, reference_at)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("confidence_failed", error=type(exc).__name__)
            return
        try:
            if self._exposure is not None:
                await self._exposure.run(state.investigation_id, reference_at)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("exposure_failed", error=type(exc).__name__)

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
                # The semaphore is held only while a collector works: the executor enters it
                # around each `collect()`, not while waiting for a rate-limit token or backing off.
                outcome = await self._executor.run(collector, target, state.semaphore)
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
                log.error("collector_persist_failed", error=type(exc).__name__)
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
        excluded = [d.lower() for d in execution.pivot_exclude_domains]
        children: list[Target] = []
        for finding in findings:
            target_type = PIVOT_TARGET_TYPES.get(finding.type)
            if target_type is None or finding.type not in pivot_types:
                continue
            if target_type is TargetType.DOMAIN and _is_excluded_domain(
                finding.normalized_value, excluded
            ):
                log.debug("pivot_skipped_generic_domain", finding_type=finding.type.value)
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
        """See `ProgressService` (the API uses the same code without an orchestrator)."""
        return await ProgressService(
            self._uow_factory, self._registry, self._config.collectors
        ).progress(investigation_id)
