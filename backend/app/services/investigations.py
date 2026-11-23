"""Investigation lifecycle: create, add targets, duplicate, close/reopen, delete, scan."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID, uuid4

import structlog
from pydantic import JsonValue

from app.core.config import ExecutionSection
from app.db.uow import UnitOfWork
from app.domain.enums import InvestigationStatus, TargetType
from app.domain.errors import (
    InvestigationBusyError,
    InvestigationClosedError,
    InvestigationNotFoundError,
    NothingToRunError,
    UnknownCollectorError,
)
from app.domain.records import AuditEvent, Investigation, OutboxEvent
from app.domain.target import Target
from app.schemas.investigation import InvestigationRead, TargetCreate
from app.services.progress import SCAN_REQUESTED_ACTION
from app.services.queue import JobQueue

log = structlog.get_logger(__name__)

DELETE_INVESTIGATION_OPERATION = "delete_investigation"
SYSTEM_ACTOR = "system"
RUN_EXPIRED_ACTION = "investigation.run_expired"
_BUSY = {InvestigationStatus.QUEUED, InvestigationStatus.RUNNING}


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Reanalysis(Protocol):
    """Recomputes entities, relationships, confidences and score from the stored findings."""

    async def run(self, investigation_id: UUID) -> bool: ...


def _subtree(root_id: UUID, targets: Sequence[Target]) -> list[UUID]:
    """The target and every pivot descendant (a child is only ever created under one parent)."""
    children: dict[UUID, list[UUID]] = {}
    for t in targets:
        if t.parent_target_id is not None:
            children.setdefault(t.parent_target_id, []).append(t.id)
    found: list[UUID] = [root_id]
    for current in found:  # grows while iterating: breadth-first
        found.extend(children.get(current, []))
    return found


def stale_after_of(execution: ExecutionSection) -> timedelta:
    """How long a RUNNING investigation may go without news before its run is declared dead: the
    run's own time limit plus a margin (arq stops a job before that, so a live run never expires).
    """
    return timedelta(
        seconds=execution.investigation_timeout_seconds + execution.stale_run_margin_seconds
    )


class InvestigationService:
    """Every mutating method takes the `actor` (who asks) so the audit trail is attributable."""

    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        clock: Callable[[], datetime] = _utc_now,
        stale_after: timedelta | None = None,
        analysis: Reanalysis | None = None,
    ) -> None:
        """`stale_after` (see `stale_after_of`) enables the recovery of runs whose worker died;
        None keeps a RUNNING investigation busy forever. `analysis` recomputes the derived data
        after a target is removed (None: left for the next run)."""
        self._uow_factory = uow_factory
        self._clock = clock
        self._stale_after = stale_after
        self._analysis = analysis

    async def create(
        self,
        name: str,
        description: str | None,
        is_synthetic: bool = False,
        *,
        owner_id: UUID | None = None,
        actor: str = SYSTEM_ACTOR,
    ) -> InvestigationRead:
        now = self._clock()
        investigation = Investigation(
            name=name,
            description=description,
            is_synthetic=is_synthetic,
            owner_id=owner_id,
            created_at=now,
            updated_at=now,
        )
        async with self._uow_factory() as uow:
            await uow.investigations.add(investigation)
            await self._audit(uow, "investigation.created", investigation.id, actor=actor)
            await uow.commit()
        return InvestigationRead.from_domain(investigation)

    async def get(self, investigation_id: UUID) -> InvestigationRead:
        async with self._uow_factory() as uow:
            investigation = await self._get(uow, investigation_id)
        return InvestigationRead.from_domain(investigation)

    async def update(
        self,
        investigation_id: UUID,
        *,
        name: str | None,
        description: str | None,
        actor: str = SYSTEM_ACTOR,
    ) -> InvestigationRead:
        async with self._uow_factory() as uow:
            await self._get_open(uow, investigation_id)
            await uow.investigations.update_details(
                investigation_id, name=name, description=description, now=self._clock()
            )
            await self._audit(
                uow,
                "investigation.updated",
                investigation_id,
                actor=actor,
                details={
                    "fields": [k for k, v in (("description", description), ("name", name)) if v]
                },
            )
            await uow.commit()
            updated = await self._get(uow, investigation_id)
        return InvestigationRead.from_domain(updated)

    async def add_target(
        self, investigation_id: UUID, target: TargetCreate, *, actor: str = SYSTEM_ACTOR
    ) -> Target:
        async with self._uow_factory() as uow:
            await self._get_open(uow, investigation_id)
            created = Target(
                investigation_id=investigation_id,
                type=target.type,
                value=target.value,
                seeds=target.seeds,
                created_at=self._clock(),
            )
            await uow.targets.add(created)
            await self._audit(
                uow,
                "target.added",
                investigation_id,
                actor=actor,
                entity_type="target",
                entity_id=created.id,
            )
            await uow.commit()
        return created

    async def remove_target(
        self, investigation_id: UUID, target_id: UUID, *, actor: str = SYSTEM_ACTOR
    ) -> None:
        """Remove the target AND what came from it (ADR-027): its pivot children, their runs,
        findings and the evidence only they used. The entities, relationships, confidences and
        Exposure Score derived from them are then recomputed, so nothing of a removed target keeps
        scoring or showing up. Refused with 409 while a run is in progress."""
        async with self._uow_factory() as uow:
            investigation = await self._get_open(uow, investigation_id)
            if await self._is_busy(uow, investigation):
                raise InvestigationBusyError(investigation_id)
            targets = await uow.targets.list_by_investigation(investigation_id)
            removed = _subtree(target_id, targets)
            findings, evidence_ids = await uow.findings.delete_by_targets(removed)
            evidence = await uow.evidence.delete_unreferenced(evidence_ids)
            await uow.targets.delete_many(removed)
            await self._audit(
                uow,
                "target.removed",
                investigation_id,
                actor=actor,
                entity_type="target",
                entity_id=target_id,
                details={
                    "targets": len(removed),
                    "findings": findings,
                    "evidence": evidence,
                },
            )
            await uow.commit()
        if (
            findings
            and self._analysis is not None
            and not await self._analysis.run(investigation_id)
        ):
            log.error("target_removal_analysis_incomplete")

    async def duplicate(
        self,
        investigation_id: UUID,
        new_name: str,
        *,
        owner_id: UUID | None = None,
        actor: str = SYSTEM_ACTOR,
    ) -> InvestigationRead:
        """Copy the investigation and its targets (new ids). Findings are NOT copied. The copy
        belongs to `owner_id` (whoever asks for it), not to the owner of the original: an admin
        who duplicates an analyst's case must not hand the copy back to the analyst."""
        now = self._clock()
        async with self._uow_factory() as uow:
            source = await self._get(uow, investigation_id)
            copy = Investigation(
                name=new_name,
                description=source.description,
                is_synthetic=source.is_synthetic,
                owner_id=owner_id,
                created_at=now,
                updated_at=now,
            )
            await uow.investigations.add(copy)
            id_map: dict[UUID, UUID] = {}
            for old in await uow.targets.list_by_investigation(investigation_id):  # parents first
                new_id = uuid4()
                id_map[old.id] = new_id
                parent = id_map.get(old.parent_target_id) if old.parent_target_id else None
                await uow.targets.add(
                    old.model_copy(
                        update={
                            "id": new_id,
                            "investigation_id": copy.id,
                            "parent_target_id": parent,
                            "pivot_depth": old.pivot_depth if parent else 0,
                            "created_at": now,
                        }
                    )
                )
            await self._audit(
                uow,
                "investigation.duplicated",
                copy.id,
                actor=actor,
                details={"source_investigation_id": str(investigation_id)},
            )
            await uow.commit()
        return InvestigationRead.from_domain(copy)

    async def close(self, investigation_id: UUID, *, actor: str = SYSTEM_ACTOR) -> None:
        async with self._uow_factory() as uow:
            investigation = await self._get(uow, investigation_id)
            if investigation.status is InvestigationStatus.CLOSED:
                return
            now = self._clock()
            await uow.investigations.set_status(
                investigation_id, InvestigationStatus.CLOSED, now=now, closed_at=now
            )
            await self._audit(uow, "investigation.closed", investigation_id, actor=actor)
            await uow.commit()

    async def reopen(self, investigation_id: UUID, *, actor: str = SYSTEM_ACTOR) -> None:
        """CLOSED -> COMPLETED if collectors already ran, otherwise DRAFT."""
        async with self._uow_factory() as uow:
            investigation = await self._get(uow, investigation_id)
            if investigation.status is not InvestigationStatus.CLOSED:
                return
            ran = await uow.collector_runs.list_by_investigation(investigation_id)
            status = InvestigationStatus.COMPLETED if ran else InvestigationStatus.DRAFT
            await uow.investigations.set_status(
                investigation_id, status, now=self._clock(), closed_at=None
            )
            await self._audit(uow, "investigation.reopened", investigation_id, actor=actor)
            await uow.commit()

    async def delete(self, investigation_id: UUID, *, actor: str = SYSTEM_ACTOR) -> None:
        """Delete EVERYTHING (DB cascade) and queue 'delete_investigation' for the graph."""
        async with self._uow_factory() as uow:
            investigation = await self._get(uow, investigation_id)
            if await self._is_busy(uow, investigation):
                raise InvestigationBusyError(investigation_id)
            await uow.investigations.delete(investigation_id)
            # Pending events carry no values, but they refer to rows that no longer exist.
            await uow.outbox.delete_by_investigation(investigation_id)
            await uow.outbox.add(
                OutboxEvent(
                    operation=DELETE_INVESTIGATION_OPERATION,
                    aggregate_type="investigation",
                    aggregate_id=investigation_id,
                    investigation_id=investigation_id,
                    created_at=self._clock(),
                )
            )
            # Not tied to the investigation (its rows are gone): only the id is kept.
            await uow.audit.add(
                AuditEvent(
                    actor=actor,
                    action="investigation.deleted",
                    entity_type="investigation",
                    entity_id=investigation_id,
                    created_at=self._clock(),
                )
            )
            await uow.commit()

    async def request_scan(
        self,
        investigation_id: UUID,
        queue: JobQueue,
        *,
        collectors: Sequence[str] | None = None,
        known_collectors: Collection[str],
        enabled_collectors: Mapping[str, frozenset[TargetType]] | None = None,
        actor: str = SYSTEM_ACTOR,
    ) -> str:
        """Mark the investigation QUEUED and enqueue its run; returns the job id.

        409 if it is already queued/running (a second run would duplicate findings; a RUNNING one
        whose worker died is expired first, see `stale_after`), closed investigations are
        refused, and unknown collector names are rejected up front. With `enabled_collectors`
        (name -> target types it supports, enabled ones only) a scan that would run nothing is
        refused with 422 before anything changes, instead of ending as a FAILED investigation.
        """
        if collectors and (unknown := sorted(set(collectors) - set(known_collectors))):
            raise UnknownCollectorError(unknown)
        async with self._uow_factory() as uow:
            investigation = await self._get_open(uow, investigation_id)
            if await self._is_busy(uow, investigation):
                raise InvestigationBusyError(investigation_id)
            if investigation.status in _BUSY:  # a dead run, just expired: it is FAILED now
                investigation = investigation.model_copy(
                    update={"status": InvestigationStatus.FAILED}
                )
            if enabled_collectors is not None:
                targets = await uow.targets.list_by_investigation(investigation_id)
                self._ensure_something_to_run(enabled_collectors, collectors, targets)
            await uow.investigations.set_status(
                investigation_id, InvestigationStatus.QUEUED, now=self._clock()
            )
            details: dict[str, JsonValue] = {"previous_status": investigation.status.value}
            if collectors:
                details["collectors"] = list(sorted(set(collectors)))
            await self._audit(
                uow, SCAN_REQUESTED_ACTION, investigation_id, actor=actor, details=details
            )
            await uow.commit()
        try:
            return await queue.enqueue_investigation(investigation_id, collectors)
        except Exception:
            # Nothing will run it: leave the investigation as it was instead of stuck in QUEUED.
            async with self._uow_factory() as uow:
                await uow.investigations.set_status(
                    investigation_id, investigation.status, now=self._clock()
                )
                await uow.commit()
            raise

    # ----------------------------------------------------------------- stale runs
    async def expire_stale_runs(self) -> int:
        """Mark FAILED every RUNNING investigation whose run outlived its limit (its worker was
        killed before it could report). Returns how many. Safe to run from several workers."""
        if self._stale_after is None:
            return 0
        now = self._clock()
        async with self._uow_factory() as uow:
            ids = await uow.investigations.list_running_since_before(now - self._stale_after)
            expired = [i for i in ids if await self._expire(uow, i, now)]
            await uow.commit()
        return len(expired)

    async def _expire(self, uow: UnitOfWork, investigation_id: UUID, now: datetime) -> bool:
        if self._stale_after is None:
            return False
        if not await uow.investigations.expire_run(
            investigation_id, cutoff=now - self._stale_after, now=now
        ):
            return False  # it finished (or was touched) in the meantime
        await self._audit(
            uow,
            RUN_EXPIRED_ACTION,
            investigation_id,
            details={"stale_after_seconds": self._stale_after.total_seconds()},
        )
        log.warning("investigation_run_expired", investigation_id=str(investigation_id))
        return True

    async def _is_busy(self, uow: UnitOfWork, investigation: Investigation) -> bool:
        """QUEUED/RUNNING means a worker owns it, unless that RUNNING run is long dead (then it is
        expired right here, in the caller's transaction, and the investigation is free again).
        QUEUED never expires: the job may legitimately wait behind others, and re-queueing it
        would run it twice."""
        if investigation.status not in _BUSY:
            return False
        if investigation.status is InvestigationStatus.RUNNING:
            return not await self._expire(uow, investigation.id, self._clock())
        return True

    @staticmethod
    def _ensure_something_to_run(
        enabled: Mapping[str, frozenset[TargetType]],
        requested: Sequence[str] | None,
        targets: Sequence[Target],
    ) -> None:
        names = [n for n in (requested or enabled) if n in enabled]
        if requested and not names:
            raise NothingToRunError(
                f"collector(s) disabled: {', '.join(sorted(set(requested)))}; enable them first"
            )
        target_types = {t.type for t in targets}
        if not any(enabled[n] & target_types for n in names):
            raise NothingToRunError("no selected collector supports any target of this case")

    # ------------------------------------------------------------------ helpers
    @staticmethod
    async def _get(uow: UnitOfWork, investigation_id: UUID) -> Investigation:
        investigation = await uow.investigations.get(investigation_id)
        if investigation is None:
            raise InvestigationNotFoundError(investigation_id)
        return investigation

    async def _get_open(self, uow: UnitOfWork, investigation_id: UUID) -> Investigation:
        investigation = await self._get(uow, investigation_id)
        if investigation.status is InvestigationStatus.CLOSED:
            raise InvestigationClosedError(investigation_id)
        return investigation

    async def _audit(
        self,
        uow: UnitOfWork,
        action: str,
        investigation_id: UUID,
        *,
        actor: str = SYSTEM_ACTOR,
        entity_type: str | None = None,
        entity_id: UUID | None = None,
        details: dict[str, JsonValue] | None = None,
    ) -> None:
        await uow.audit.add(
            AuditEvent(
                investigation_id=investigation_id,
                actor=actor,
                action=action,
                entity_type=entity_type or "investigation",
                entity_id=entity_id or investigation_id,
                details=dict(details or {}),
                created_at=self._clock(),
            )
        )
