"""graph_outbox persistence (ADR-004). Consumed by GraphSyncService (app.graph.sync)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa

from app.domain.records import Entity, OutboxEvent, Relationship
from app.models import OutboxRow
from app.repositories.base import BaseRepository
from app.repositories.mappers import outbox_to_domain, outbox_to_row

# Operation names the graph sync understands (kept equal to app.graph.sync by a unit test).
OP_UPSERT_ENTITY = "upsert_entity"
OP_UPSERT_RELATIONSHIP = "upsert_relationship"
OP_DELETE_RELATIONSHIP = "delete_relationship"
OP_DELETE_ENTITY = "delete_entity"


def entity_upsert_event(record: Entity, now: datetime) -> OutboxEvent:
    """The event that makes the graph re-read `record` (written in the same transaction)."""
    return OutboxEvent(
        operation=OP_UPSERT_ENTITY,
        aggregate_type="entity",
        aggregate_id=record.id,
        investigation_id=record.investigation_id,
        # No entity values: the outbox outlives the investigation and must never hold personal
        # data. The sync re-reads the row by id (ADR-020 (1)).
        payload={"type": record.type.value},
        created_at=now,
    )


def relationship_upsert_event(record: Relationship, now: datetime) -> OutboxEvent:
    return OutboxEvent(
        operation=OP_UPSERT_RELATIONSHIP,
        aggregate_type="relationship",
        aggregate_id=record.id,
        investigation_id=record.investigation_id,
        payload={
            "type": record.type.value,
            "source_entity_id": str(record.source_entity_id),
            "target_entity_id": str(record.target_entity_id),
            "confidence": record.confidence,
            "provenance_kind": record.provenance_kind.value,
            "created_by": record.created_by,
        },
        created_at=now,
    )


class OutboxRepository(BaseRepository):
    async def add(self, event: OutboxEvent) -> None:
        self._session.add(outbox_to_row(event))
        await self._session.flush()

    async def list_pending(self, *, limit: int = 100, after_id: int = 0) -> list[OutboxEvent]:
        """Unprocessed events in id order. `after_id` pages past events a caller already tried."""
        result = await self._session.scalars(
            sa.select(OutboxRow)
            .where(OutboxRow.processed_at.is_(None), OutboxRow.id > after_id)
            .order_by(OutboxRow.id)
            .limit(limit)
        )
        return [outbox_to_domain(r) for r in result]

    async def list_by_investigation(self, investigation_id: UUID) -> list[OutboxEvent]:
        result = await self._session.scalars(
            sa.select(OutboxRow)
            .where(OutboxRow.investigation_id == investigation_id)
            .order_by(OutboxRow.id)
        )
        return [outbox_to_domain(r) for r in result]

    async def delete_by_investigation(self, investigation_id: UUID) -> None:
        """Remove every event of an investigation (it is being deleted for good)."""
        await self._session.execute(
            sa.delete(OutboxRow).where(OutboxRow.investigation_id == investigation_id)
        )

    async def purge_processed(self, *, before: datetime) -> int:
        """Delete events processed before `before`; returns how many."""
        result = await self._session.execute(
            sa.delete(OutboxRow).where(
                OutboxRow.processed_at.is_not(None), OutboxRow.processed_at < before
            )
        )
        return int(getattr(result, "rowcount", 0) or 0)

    async def mark_processed(self, event_id: int, *, at: datetime) -> None:
        await self._session.execute(
            sa.update(OutboxRow).where(OutboxRow.id == event_id).values(processed_at=at)
        )

    async def mark_failed(self, event_id: int, *, error: str) -> None:
        """The event stays pending; `attempts` counts how many times it was tried."""
        await self._session.execute(
            sa.update(OutboxRow)
            .where(OutboxRow.id == event_id)
            .values(attempts=OutboxRow.attempts + 1, last_error=error[:2000])
        )
