"""GraphSyncService: project PostgreSQL into the graph through the outbox (ADR-004).

PostgreSQL is the source of truth. An outbox event only says "this aggregate changed": the
service re-reads the current rows, so a stale payload can never overwrite newer data, and the
order of events inside a batch does not matter. Every write is an idempotent upsert, hence a
crash between "applied to Neo4j" and "marked processed" just repeats harmlessly.

Failure handling: a batch is applied in bulk; if that fails, its events are retried one by one so
a poison event only costs itself (`attempts + 1`, `last_error`) and never blocks the rest. If the
graph is unreachable the drain stops and leaves everything pending (the pipeline never depends on
Neo4j being up).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID

import structlog

from app.core.config import GraphSection
from app.db.uow import UnitOfWork
from app.domain.records import Entity, OutboxEvent, Relationship
from app.graph.store import GraphStore, GraphUnavailableError

log = structlog.get_logger(__name__)

# Same strings the writers use (app.services.correlation / app.services.investigations);
# a unit test keeps them in sync (the graph layer does not import services).
OP_UPSERT_ENTITY = "upsert_entity"
OP_UPSERT_RELATIONSHIP = "upsert_relationship"
OP_DELETE_RELATIONSHIP = "delete_relationship"
OP_DELETE_ENTITY = "delete_entity"
OP_DELETE_INVESTIGATION = "delete_investigation"

KNOWN_OPERATIONS = frozenset(
    {
        OP_UPSERT_ENTITY,
        OP_UPSERT_RELATIONSHIP,
        OP_DELETE_RELATIONSHIP,
        OP_DELETE_ENTITY,
        OP_DELETE_INVESTIGATION,
    }
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class GraphSyncService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        store: GraphStore,
        config: GraphSection,
        *,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._uow_factory = uow_factory
        self._store = store
        self._batch_size = config.outbox_batch_size
        self._retention = timedelta(hours=config.outbox_retention_hours)
        self._clock = clock
        self._schema_ready = False

    async def _ensure_schema(self) -> None:
        if not self._schema_ready:
            await self._store.ensure_schema()
            self._schema_ready = True

    # ------------------------------------------------------------------ incremental
    async def drain(self, max_batches: int | None = None) -> int:
        """Apply pending outbox events in batches; returns how many were applied.

        Events that fail stay pending and are skipped for the rest of this call.
        """
        applied = 0
        batches = 0
        cursor = 0
        try:
            await self._ensure_schema()
            while max_batches is None or batches < max_batches:
                async with self._uow_factory() as uow:
                    events = await uow.outbox.list_pending(limit=self._batch_size, after_id=cursor)
                if not events:
                    break
                batches += 1
                cursor = max(e.id for e in events if e.id is not None)
                applied += await self._process(events)
        except GraphUnavailableError as exc:
            log.warning("graph_sync_unavailable", error=type(exc).__name__, applied=applied)
        await self._purge_processed()
        return applied

    async def _purge_processed(self) -> None:
        """Processed events are only kept for `outbox_retention_hours` (no unbounded growth)."""
        async with self._uow_factory() as uow:
            removed = await uow.outbox.purge_processed(before=self._clock() - self._retention)
            await uow.commit()
        if removed:
            log.info("graph_outbox_purged", removed=removed)

    async def _process(self, events: Sequence[OutboxEvent]) -> int:
        try:
            await self._apply(events)
            return len(events)
        except GraphUnavailableError:
            raise
        except Exception as exc:
            if len(events) == 1:
                await self._record_failure(events[0], exc)
                return 0
        applied = 0
        for event in events:  # isolate the culprit; the others still go through
            try:
                await self._apply([event])
                applied += 1
            except GraphUnavailableError:
                raise
            except Exception as exc:
                await self._record_failure(event, exc)
        return applied

    async def _record_failure(self, event: OutboxEvent, exc: Exception) -> None:
        log.warning(
            "graph_sync_event_failed",
            event_id=event.id,
            operation=event.operation,
            error=type(exc).__name__,
        )
        if event.id is None:
            return
        async with self._uow_factory() as uow:
            await uow.outbox.mark_failed(event.id, error=type(exc).__name__)
            await uow.commit()

    async def _apply(self, events: Sequence[OutboxEvent]) -> None:
        unknown = {e.operation for e in events} - KNOWN_OPERATIONS
        if unknown:
            raise ValueError(f"unknown outbox operation(s): {sorted(unknown)}")

        entity_ids = {e.aggregate_id for e in events if e.operation == OP_UPSERT_ENTITY}
        relationship_events = [
            e for e in events if e.operation in (OP_UPSERT_RELATIONSHIP, OP_DELETE_RELATIONSHIP)
        ]
        entity_delete_events = [e for e in events if e.operation == OP_DELETE_ENTITY]
        investigations_deleted = {
            e.investigation_id for e in events if e.operation == OP_DELETE_INVESTIGATION
        }

        async with self._uow_factory() as uow:
            entities = {e.id: e for e in await uow.entities.get_many(entity_ids)}
            # Same rule as for relationships: an entity row that no longer exists means "delete"
            # (a later upsert of the same id that found its row is a re-creation, and wins).
            alive = {
                e.id
                for e in await uow.entities.get_many({e.aggregate_id for e in entity_delete_events})
            }
            entity_gone: dict[UUID, list[UUID]] = defaultdict(list)
            for event in entity_delete_events:
                if event.aggregate_id not in alive:
                    entity_gone[event.investigation_id].append(event.aggregate_id)
            relationships = {
                r.id: r
                for r in await uow.relationships.get_many(
                    {e.aggregate_id for e in relationship_events}
                )
            }
            # A relationship needs both endpoints in the graph, whatever happened to their own
            # events: load the missing ones (upserts are idempotent).
            endpoints = {
                end
                for r in relationships.values()
                for end in (r.source_entity_id, r.target_entity_id)
                if end not in entities
            }
            for entity in await uow.entities.get_many(endpoints):
                entities[entity.id] = entity

            # A relationship row that no longer exists means "delete" (state-based, not payload).
            gone: dict[UUID, list[UUID]] = defaultdict(list)
            for event in relationship_events:
                if event.aggregate_id not in relationships:
                    gone[event.investigation_id].append(event.aggregate_id)

            await self._store.upsert_entities(list(entities.values()))
            await self._store.upsert_relationships(list(relationships.values()))
            for investigation_id, ids in gone.items():
                await self._store.delete_relationships(investigation_id, ids)
            for investigation_id, ids in entity_gone.items():
                await self._store.delete_entities(investigation_id, ids)
            for investigation_id in investigations_deleted:
                await self._store.delete_investigation(investigation_id)
                # Nothing of a deleted investigation may remain, not even its own events.
                await uow.outbox.delete_by_investigation(investigation_id)

            now = self._clock()
            for event in events:
                if event.id is not None:
                    await uow.outbox.mark_processed(event.id, at=now)
            await uow.commit()

    # ------------------------------------------------------------------ rebuild
    async def rebuild(self, investigation_id: UUID | None = None) -> int:
        """Rebuild the projection from PostgreSQL (one investigation, or everything).

        Returns the number of entities + relationships written. Pending outbox events are left
        alone: replaying them afterwards is idempotent.
        """
        await self._ensure_schema()
        async with self._uow_factory() as uow:
            ids = [investigation_id] if investigation_id else await uow.investigations.list_ids()
        if investigation_id is None:
            await self._store.clear()
        else:
            await self._store.delete_investigation(investigation_id)

        written = 0
        for current in ids:
            async with self._uow_factory() as uow:
                entities = await uow.entities.list_all(current)
                relationships = await uow.relationships.list_all(current)
            written += await self._write_chunks(entities, relationships)
        return written

    async def _write_chunks(
        self, entities: Sequence[Entity], relationships: Sequence[Relationship]
    ) -> int:
        size = self._batch_size
        for i in range(0, len(entities), size):
            await self._store.upsert_entities(entities[i : i + size])
        for i in range(0, len(relationships), size):
            await self._store.upsert_relationships(relationships[i : i + size])
        return len(entities) + len(relationships)
