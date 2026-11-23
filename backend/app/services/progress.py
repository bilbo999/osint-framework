"""Per-collector progress of an investigation (SPECS.md §22). Reads only the database, so the
API process answers it without owning an orchestrator (the worker does the running)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from app.collectors.registry import CollectorRegistry
from app.core.config import CollectorsConfig
from app.db.uow import UnitOfWork
from app.domain.enums import CollectorRunStatus, InvestigationStatus
from app.domain.records import AuditEvent
from app.services.errors import InvestigationNotFoundError

RUN_STARTED_ACTION = "investigation.run_started"
SCAN_REQUESTED_ACTION = "investigation.scan_requested"


@dataclass(frozen=True, slots=True)
class CollectorProgress:
    """One row of the progress bar. PENDING = not finished (queued or running)."""

    collector: str
    target_id: UUID
    status: CollectorRunStatus
    findings: int
    duration_seconds: float | None


class ProgressService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        registry: CollectorRegistry,
        collectors_config: CollectorsConfig,
    ) -> None:
        self._uow_factory = uow_factory
        self._registry = registry
        self._collectors_config = collectors_config

    async def progress(self, investigation_id: UUID) -> list[CollectorProgress]:
        """One entry per (collector, target): the latest persisted run, plus PENDING entries
        for planned pairs that have not finished while the investigation is queued/running."""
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
            if self._collectors_config.resolve(cls.name).enabled
        ]
