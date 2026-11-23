"""GraphSyncService on SQLite + InMemoryGraphStore: batching, idempotency, failures, rebuild."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from uuid import UUID

import pytest

from app.core.config import AppConfig, GraphSection
from app.db.uow import UnitOfWork
from app.domain.records import Entity, OutboxEvent, Relationship
from app.graph import sync as sync_module
from app.graph.store import GraphUnavailableError, InMemoryGraphStore
from app.graph.sync import GraphSyncService
from app.services import correlation, investigations
from app.services.investigations import InvestigationService
from tests.conftest import FIXED_NOW
from tests.unit.graph.builders import Sample, make_sample

BIG = 10_000


@pytest.fixture
def graph_config(app_config: AppConfig) -> GraphSection:
    return app_config.settings.graph.model_copy(update={"outbox_batch_size": 2})


@pytest.fixture
def store() -> InMemoryGraphStore:
    return InMemoryGraphStore()


@pytest.fixture
def sync(
    uow_factory: Callable[[], UnitOfWork], store: InMemoryGraphStore, graph_config: GraphSection
) -> GraphSyncService:
    return GraphSyncService(uow_factory, store, graph_config, clock=lambda: FIXED_NOW)


def event(operation: str, aggregate_type: str, aggregate_id: UUID, inv: UUID) -> OutboxEvent:
    return OutboxEvent(
        operation=operation,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        investigation_id=inv,
        created_at=FIXED_NOW,
    )


async def seed(
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    *,
    events: bool = True,
) -> Sample:
    """Persist the sample graph in PostgreSQL(SQLite) and queue the events the correlation would."""
    inv = await investigation_service.create("case", None)
    data = make_sample(inv.id)
    async with uow_factory() as uow:
        for entity in data.entities:
            await uow.entities.add(entity)
            if events:
                await uow.outbox.add(
                    event(sync_module.OP_UPSERT_ENTITY, "entity", entity.id, inv.id)
                )
        for rel in data.relationships:
            await uow.relationships.add(rel)
            if events:
                await uow.outbox.add(
                    event(sync_module.OP_UPSERT_RELATIONSHIP, "relationship", rel.id, inv.id)
                )
        await uow.commit()
    return data


async def pending(uow_factory: Callable[[], UnitOfWork]) -> list[OutboxEvent]:
    async with uow_factory() as uow:
        return await uow.outbox.list_pending(limit=BIG)


async def dump(store: InMemoryGraphStore, inv: UUID) -> tuple[list[str], list[str]]:
    sub = await store.subgraph(inv, None, 0.0, BIG)
    return (
        sorted(n.model_dump_json() for n in sub.nodes),
        sorted(e.model_dump_json() for e in sub.edges),
    )


def test_operation_names_match_the_writers() -> None:
    assert sync_module.OP_UPSERT_ENTITY == correlation.OP_UPSERT_ENTITY
    assert sync_module.OP_UPSERT_RELATIONSHIP == correlation.OP_UPSERT_RELATIONSHIP
    assert sync_module.OP_DELETE_RELATIONSHIP == correlation.OP_DELETE_RELATIONSHIP
    assert sync_module.OP_DELETE_ENTITY == correlation.OP_DELETE_ENTITY
    assert sync_module.OP_DELETE_INVESTIGATION == investigations.DELETE_INVESTIGATION_OPERATION


async def test_drain_applies_everything_in_batches(
    sync: GraphSyncService,
    store: InMemoryGraphStore,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    data = await seed(uow_factory, investigation_service)  # 14 events, batch size 2

    first = await sync.drain(max_batches=1)
    assert first == 2
    assert len(await pending(uow_factory)) == 12

    rest = await sync.drain()
    assert rest == 12
    assert await pending(uow_factory) == []
    sub = await store.subgraph(data.investigation_id, None, 0.0, BIG)
    assert len(sub.nodes) == 8
    assert len(sub.edges) == 6
    assert store.schema_ensured == 1  # ensured once, not per batch


async def test_drain_marks_processed_with_the_clock(
    sync: GraphSyncService,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    data = await seed(uow_factory, investigation_service)
    await sync.drain()
    async with uow_factory() as uow:
        events = await uow.outbox.list_by_investigation(data.investigation_id)
    assert events
    assert all(e.processed_at == FIXED_NOW for e in events)


async def test_reprocessing_is_idempotent(
    sync: GraphSyncService,
    store: InMemoryGraphStore,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    data = await seed(uow_factory, investigation_service)
    await sync.drain()
    before = await dump(store, data.investigation_id)

    async with uow_factory() as uow:  # the same events again
        for entity in data.entities:
            await uow.outbox.add(
                event(sync_module.OP_UPSERT_ENTITY, "entity", entity.id, entity.investigation_id)
            )
        for rel in data.relationships:
            await uow.outbox.add(
                event(
                    sync_module.OP_UPSERT_RELATIONSHIP, "relationship", rel.id, rel.investigation_id
                )
            )
        await uow.commit()
    assert await sync.drain() == 14
    assert await dump(store, data.investigation_id) == before


class PoisonedStore(InMemoryGraphStore):
    """Refuses to write one specific entity value (a 'poison' event)."""

    def __init__(self, bad_value: str) -> None:
        super().__init__()
        self.bad_value = bad_value

    async def upsert_entities(self, entities: Sequence[Entity]) -> None:
        if any(e.normalized_value == self.bad_value for e in entities):
            raise ValueError("cannot project this entity")
        await super().upsert_entities(entities)


async def test_a_failing_event_stays_pending_and_does_not_block_the_others(
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    graph_config: GraphSection,
) -> None:
    store = PoisonedStore("192.0.2.1")
    sync = GraphSyncService(uow_factory, store, graph_config, clock=lambda: FIXED_NOW)
    data = await seed(uow_factory, investigation_service)

    applied = await sync.drain()

    left = await pending(uow_factory)
    bad = [e for e in left if e.aggregate_id == data.ip1.id]
    assert len(bad) == 1
    assert bad[0].attempts == 1
    assert "ValueError" in (bad[0].last_error or "")
    # the relationship that needed ip1 as an endpoint fails with it; every other event went through
    assert applied == 14 - len(left)
    assert {e.aggregate_id for e in left} <= {data.ip1.id, data.relationships[1].id}
    assert data.domain.id in {
        n.id for n in (await store.subgraph(data.investigation_id, None, 0.0, BIG)).nodes
    }

    await sync.drain()  # retried on the next drain: attempts keep counting
    assert [e.attempts for e in await pending(uow_factory) if e.aggregate_id == data.ip1.id] == [2]


async def test_graph_down_leaves_every_event_pending_untouched(
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    graph_config: GraphSection,
) -> None:
    class Down(InMemoryGraphStore):
        async def ensure_schema(self) -> None:
            raise GraphUnavailableError("ServiceUnavailable")

    sync = GraphSyncService(uow_factory, Down(), graph_config, clock=lambda: FIXED_NOW)
    await seed(uow_factory, investigation_service)

    assert await sync.drain() == 0  # does not raise: the pipeline never depends on Neo4j
    left = await pending(uow_factory)
    assert len(left) == 14
    assert all(e.attempts == 0 for e in left)


async def test_outbox_accumulates_while_down_and_drains_when_back(
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    graph_config: GraphSection,
) -> None:
    class Flaky(InMemoryGraphStore):
        up = False

        async def upsert_entities(self, entities: Sequence[Entity]) -> None:
            if not self.up:
                raise GraphUnavailableError("ServiceUnavailable")
            await super().upsert_entities(entities)

    store = Flaky()
    sync = GraphSyncService(uow_factory, store, graph_config, clock=lambda: FIXED_NOW)
    data = await seed(uow_factory, investigation_service)

    assert await sync.drain() == 0
    store.up = True
    assert await sync.drain() == 14
    assert len((await store.subgraph(data.investigation_id, None, 0.0, BIG)).nodes) == 8


async def test_unknown_operation_fails_alone(
    sync: GraphSyncService,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    inv = await investigation_service.create("case", None)
    async with uow_factory() as uow:
        await uow.outbox.add(event("explode", "entity", inv.id, inv.id))
        await uow.commit()
    assert await sync.drain() == 0
    (left,) = await pending(uow_factory)
    assert left.attempts == 1
    assert left.last_error == "ValueError"  # type only: messages could embed personal data


async def test_relationship_event_alone_loads_its_endpoints(
    sync: GraphSyncService,
    store: InMemoryGraphStore,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    data = await seed(uow_factory, investigation_service, events=False)
    rel = data.relationships[0]
    async with uow_factory() as uow:
        await uow.outbox.add(
            event(sync_module.OP_UPSERT_RELATIONSHIP, "relationship", rel.id, rel.investigation_id)
        )
        await uow.commit()
    assert await sync.drain() == 1
    sub = await store.subgraph(data.investigation_id, None, 0.0, BIG)
    assert {n.id for n in sub.nodes} >= {rel.source_entity_id, rel.target_entity_id}
    assert [e.id for e in sub.edges] == [rel.id]


async def test_delete_relationship_event_removes_the_edge(
    sync: GraphSyncService,
    store: InMemoryGraphStore,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    data = await seed(uow_factory, investigation_service)
    await sync.drain()
    gone = data.relationships[3]  # sub -> ip2
    async with uow_factory() as uow:
        await uow.relationships.delete(gone.id)
        await uow.outbox.add(
            event(
                sync_module.OP_DELETE_RELATIONSHIP, "relationship", gone.id, gone.investigation_id
            )
        )
        await uow.commit()
    assert await sync.drain() == 1
    sub = await store.subgraph(data.investigation_id, None, 0.0, BIG)
    assert len(sub.edges) == 5
    assert gone.id not in {e.id for e in sub.edges}


async def test_delete_investigation_event_clears_only_that_investigation(
    sync: GraphSyncService,
    store: InMemoryGraphStore,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    keep = await seed(uow_factory, investigation_service)
    doomed = await seed(uow_factory, investigation_service)
    await sync.drain()
    async with uow_factory() as uow:
        await uow.investigations.delete(doomed.investigation_id)
        await uow.outbox.add(
            event(
                sync_module.OP_DELETE_INVESTIGATION,
                "investigation",
                doomed.investigation_id,
                doomed.investigation_id,
            )
        )
        await uow.commit()
    assert await sync.drain() == 1
    assert (await store.subgraph(doomed.investigation_id, None, 0.0, BIG)).nodes == []
    assert len((await store.subgraph(keep.investigation_id, None, 0.0, BIG)).nodes) == 8


async def test_stale_payload_never_wins_over_postgresql(
    sync: GraphSyncService,
    store: InMemoryGraphStore,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    data = await seed(uow_factory, investigation_service)
    stale = event(
        sync_module.OP_UPSERT_RELATIONSHIP,
        "relationship",
        data.relationships[1].id,
        data.investigation_id,
    )
    stale.payload["confidence"] = 0.01
    async with uow_factory() as uow:
        await uow.outbox.add(stale)
        await uow.commit()
    await sync.drain()
    sub = await store.subgraph(data.investigation_id, None, 0.0, BIG)
    assert next(e for e in sub.edges if e.id == data.relationships[1].id).confidence == 0.9


# --------------------------------------------------------------------------- rebuild
async def test_rebuild_equals_incremental_sync(
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    graph_config: GraphSection,
) -> None:
    incremental, rebuilt = InMemoryGraphStore(), InMemoryGraphStore()
    data = await seed(uow_factory, investigation_service)
    await GraphSyncService(uow_factory, incremental, graph_config).drain()

    count = await GraphSyncService(uow_factory, rebuilt, graph_config).rebuild(
        data.investigation_id
    )

    assert count == 14
    assert await dump(rebuilt, data.investigation_id) == await dump(
        incremental, data.investigation_id
    )


async def test_rebuild_replaces_stale_graph_content(
    sync: GraphSyncService,
    store: InMemoryGraphStore,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    data = await seed(uow_factory, investigation_service, events=False)
    ghost = make_sample(data.investigation_id).person.model_copy(
        update={"normalized_value": "ghost"}
    )
    ghost = ghost.model_copy(update={"id": UUID(int=1)})
    await store.upsert_entities([ghost])  # something PostgreSQL does not know about

    await sync.rebuild(data.investigation_id)

    ids = {n.id for n in (await store.subgraph(data.investigation_id, None, 0.0, BIG)).nodes}
    assert ghost.id not in ids
    assert len(ids) == 8


async def test_rebuild_everything_wipes_orphans_and_covers_all_investigations(
    sync: GraphSyncService,
    store: InMemoryGraphStore,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    one = await seed(uow_factory, investigation_service, events=False)
    two = await seed(uow_factory, investigation_service, events=False)
    orphan = make_sample(UUID(int=7))  # investigation no longer in PostgreSQL
    await store.upsert_entities(orphan.entities)

    assert await sync.rebuild() == 28

    assert (await store.subgraph(orphan.investigation_id, None, 0.0, BIG)).nodes == []
    for data in (one, two):
        assert len((await store.subgraph(data.investigation_id, None, 0.0, BIG)).nodes) == 8


async def test_rebuild_of_a_missing_investigation_just_clears_it(
    sync: GraphSyncService, store: InMemoryGraphStore
) -> None:
    orphan = make_sample(UUID(int=9))
    await store.upsert_entities(orphan.entities)
    assert await sync.rebuild(orphan.investigation_id) == 0
    assert (await store.subgraph(orphan.investigation_id, None, 0.0, BIG)).nodes == []


def test_relationship_alias_is_the_record_type() -> None:
    assert Relationship.__name__ == "Relationship"


async def test_applying_a_deletion_removes_every_event_of_that_investigation(
    sync: GraphSyncService,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    data = await seed(uow_factory, investigation_service)
    async with uow_factory() as uow:
        await uow.outbox.add(
            event(
                sync_module.OP_DELETE_INVESTIGATION,
                "investigation",
                data.investigation_id,
                data.investigation_id,
            )
        )
        await uow.commit()

    await sync.drain()

    async with uow_factory() as uow:
        assert await uow.outbox.list_by_investigation(data.investigation_id) == []


async def test_processed_events_are_purged_after_the_retention(
    uow_factory: Callable[[], UnitOfWork],
    store: InMemoryGraphStore,
    graph_config: GraphSection,
    investigation_service: InvestigationService,
) -> None:
    from datetime import timedelta

    data = await seed(uow_factory, investigation_service)
    first = GraphSyncService(uow_factory, store, graph_config, clock=lambda: FIXED_NOW)
    await first.drain()
    async with uow_factory() as uow:
        assert await uow.outbox.list_by_investigation(data.investigation_id)

    later = FIXED_NOW + timedelta(hours=graph_config.outbox_retention_hours, minutes=1)
    await GraphSyncService(uow_factory, store, graph_config, clock=lambda: later).drain()

    async with uow_factory() as uow:
        assert await uow.outbox.list_by_investigation(data.investigation_id) == []


async def test_failed_events_keep_only_the_exception_type(
    uow_factory: Callable[[], UnitOfWork],
    graph_config: GraphSection,
    investigation_service: InvestigationService,
) -> None:
    store = InMemoryGraphStore()
    sync = GraphSyncService(uow_factory, store, graph_config, clock=lambda: FIXED_NOW)
    inv = await investigation_service.create("case", None)
    async with uow_factory() as uow:
        await uow.outbox.add(event("explode jroe@example.com", "entity", inv.id, inv.id))
        await uow.commit()
    await sync.drain()
    (left,) = await pending(uow_factory)
    assert left.last_error == "ValueError"
