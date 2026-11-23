"""Investigation lifecycle: create, add targets, duplicate, close/reopen, delete, scan."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from datetime import UTC, datetime
from uuid import UUID, uuid4

from pydantic import JsonValue

from app.db.uow import UnitOfWork
from app.domain.enums import InvestigationStatus
from app.domain.records import AuditEvent, Investigation, OutboxEvent
from app.domain.target import Target
from app.schemas.investigation import InvestigationRead, TargetCreate
from app.services.errors import (
    InvestigationBusyError,
    InvestigationClosedError,
    InvestigationNotFoundError,
    UnknownCollectorError,
)
from app.services.queue import JobQueue

DELETE_INVESTIGATION_OPERATION = "delete_investigation"
SYSTEM_ACTOR = "system"
_BUSY = {InvestigationStatus.QUEUED, InvestigationStatus.RUNNING}


def _utc_now() -> datetime:
    return datetime.now(UTC)


class InvestigationService:
    """Every mutating method takes the `actor` (who asks) so the audit trail is attributable."""

    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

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
        async with self._uow_factory() as uow:
            await self._get_open(uow, investigation_id)
            await uow.targets.delete(target_id)
            await self._audit(
                uow,
                "target.removed",
                investigation_id,
                actor=actor,
                entity_type="target",
                entity_id=target_id,
            )
            await uow.commit()

    async def duplicate(
        self, investigation_id: UUID, new_name: str, *, actor: str = SYSTEM_ACTOR
    ) -> InvestigationRead:
        """Copy the investigation and its targets (new ids). Findings are NOT copied."""
        now = self._clock()
        async with self._uow_factory() as uow:
            source = await self._get(uow, investigation_id)
            copy = Investigation(
                name=new_name,
                description=source.description,
                is_synthetic=source.is_synthetic,
                owner_id=source.owner_id,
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
            if investigation.status in _BUSY:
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
        actor: str = SYSTEM_ACTOR,
    ) -> str:
        """Mark the investigation QUEUED and enqueue its run; returns the job id.

        409 if it is already queued/running (a second run would duplicate findings), closed
        investigations are refused, and unknown collector names are rejected up front.
        """
        if collectors and (unknown := sorted(set(collectors) - set(known_collectors))):
            raise UnknownCollectorError(unknown)
        async with self._uow_factory() as uow:
            investigation = await self._get_open(uow, investigation_id)
            if investigation.status in _BUSY:
                raise InvestigationBusyError(investigation_id)
            await uow.investigations.set_status(
                investigation_id, InvestigationStatus.QUEUED, now=self._clock()
            )
            await self._audit(
                uow,
                "investigation.scan_requested",
                investigation_id,
                actor=actor,
                details={"collectors": list(sorted(set(collectors)))} if collectors else None,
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
