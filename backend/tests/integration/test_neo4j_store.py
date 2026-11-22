"""Neo4jGraphStore against a REAL Neo4j. Skipped unless OSINT_TEST_NEO4J_URI is set.

    docker compose up -d neo4j
    OSINT_TEST_NEO4J_URI=bolt://localhost:7687 uv run pytest -m integration tests/integration/test_neo4j_store.py -q

Credentials come from NEO4J_USER / NEO4J_PASSWORD (environment or .env). Every test uses a random
investigation id and deletes it afterwards. The query semantics themselves are covered by
tests/unit/graph/test_queries_inmemory.py, which also runs against Neo4j when configured.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable
from uuid import UUID, uuid4

import pytest
from neo4j import AsyncDriver

from app.core.config import AppConfig
from app.core.settings import EnvSettings
from app.db.uow import UnitOfWork
from app.domain.records import OutboxEvent
from app.graph.driver import create_driver
from app.graph.store import GraphUnavailableError, Neo4jGraphStore
from app.graph.sync import GraphSyncService
from app.services.investigations import InvestigationService
from tests.unit.graph.builders import make_sample

NEO4J_URI = os.environ.get("OSINT_TEST_NEO4J_URI", "")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not NEO4J_URI, reason="OSINT_TEST_NEO4J_URI not set"),
]


@pytest.fixture
async def driver() -> AsyncIterator[AsyncDriver]:
    env = EnvSettings()
    env.neo4j_uri = NEO4J_URI
    drv = create_driver(env)
    try:
        yield drv
    finally:
        await drv.close()


@pytest.fixture
async def store(driver: AsyncDriver, investigation_id: UUID) -> AsyncIterator[Neo4jGraphStore]:
    s = Neo4jGraphStore(driver)
    await s.ensure_schema()
    try:
        yield s
    finally:
        await s.delete_investigation(investigation_id)


async def count(driver: AsyncDriver, query: str, **params: str) -> int:
    async with driver.session() as session:
        result = await session.run(query, **params)  # type: ignore[arg-type]
        record = await result.single()
    assert record is not None
    return int(record["c"])


async def test_constraints_and_indexes_are_created_and_ensure_is_idempotent(
    store: Neo4jGraphStore, driver: AsyncDriver
) -> None:
    await store.ensure_schema()  # a second run must not fail
    async with driver.session() as session:
        constraints = [r["name"] async for r in await session.run("SHOW CONSTRAINTS")]
        indexes = [r["name"] async for r in await session.run("SHOW INDEXES")]
    assert "entity_id_unique" in constraints
    assert "entity_investigation" in indexes
    assert "rel_resolves_to_id" in indexes


async def test_upsert_is_idempotent_and_uses_label_per_type(
    store: Neo4jGraphStore, driver: AsyncDriver, investigation_id: UUID
) -> None:
    data = make_sample(investigation_id)
    for _ in range(2):
        await store.upsert_entities(data.entities)
        await store.upsert_relationships(data.relationships)
    inv = str(investigation_id)
    q = "MATCH (n:Entity {investigation_id: $inv}) RETURN count(n) AS c"
    assert await count(driver, q, inv=inv) == 8
    q = "MATCH ()-[r {investigation_id: $inv}]->() RETURN count(r) AS c"
    assert await count(driver, q, inv=inv) == 6
    q = "MATCH (n:Entity:IpAddress {investigation_id: $inv}) RETURN count(n) AS c"
    assert await count(driver, q, inv=inv) == 2
    q = "MATCH (n:Entity:AutonomousSystem {investigation_id: $inv}) RETURN count(n) AS c"
    assert await count(driver, q, inv=inv) == 1


async def test_stored_properties_follow_the_contract(
    store: Neo4jGraphStore, driver: AsyncDriver, investigation_id: UUID
) -> None:
    data = make_sample(investigation_id)
    await store.upsert_entities(data.entities)
    await store.upsert_relationships(data.relationships)
    async with driver.session() as session:
        node = await (
            await session.run(
                "MATCH (n:Domain {investigation_id: $inv}) RETURN n", inv=str(investigation_id)
            )
        ).single()
        rel = await (
            await session.run(
                "MATCH ()-[r:ASSOCIATED_WITH {investigation_id: $inv}]->() RETURN r",
                inv=str(investigation_id),
            )
        ).single()
    assert node is not None
    assert rel is not None
    assert dict(node["n"]) == {
        "id": str(data.domain.id),
        "investigation_id": str(investigation_id),
        "type": "domain",
        "value": "example.com",
        "is_synthetic": False,
        "sources": ["dns"],
    }
    props = dict(rel["r"])
    assert props["provenance_kind"] == "CORRELATED"
    assert props["confidence"] == 0.6
    assert props["evidence_finding_ids"] == []
    assert props["investigation_id"] == str(investigation_id)


async def test_delete_investigation_cleans_everything_and_spares_others(
    store: Neo4jGraphStore, driver: AsyncDriver, investigation_id: UUID
) -> None:
    other = make_sample(uuid4())
    mine = make_sample(investigation_id)
    try:
        for data in (mine, other):
            await store.upsert_entities(data.entities)
            await store.upsert_relationships(data.relationships)
        await store.delete_investigation(investigation_id)
        assert (
            await count(
                driver,
                "MATCH (n:Entity {investigation_id: $inv}) RETURN count(n) AS c",
                inv=str(investigation_id),
            )
            == 0
        )
        assert (
            await count(
                driver,
                "MATCH ()-[r {investigation_id: $inv}]->() RETURN count(r) AS c",
                inv=str(investigation_id),
            )
            == 0
        )
        assert (
            await count(
                driver,
                "MATCH (n:Entity {investigation_id: $inv}) RETURN count(n) AS c",
                inv=str(other.investigation_id),
            )
            == 8
        )
    finally:
        await store.delete_investigation(other.investigation_id)


async def test_unreachable_neo4j_raises_graph_unavailable() -> None:
    env = EnvSettings()
    env.neo4j_uri = "bolt://127.0.0.1:1"  # nothing listens here
    drv = create_driver(env)
    try:
        with pytest.raises(GraphUnavailableError):
            await Neo4jGraphStore(drv).ensure_schema()
    finally:
        await drv.close()


async def test_outbox_sync_and_rebuild_project_into_real_neo4j(
    driver: AsyncDriver,
    store: Neo4jGraphStore,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    app_config: AppConfig,
) -> None:
    """PostgreSQL(SQLite) -> outbox -> Neo4j, and `rebuild` yields the same graph."""
    inv = await investigation_service.create("case", None)
    data = make_sample(inv.id)
    async with uow_factory() as uow:
        for entity in data.entities:
            await uow.entities.add(entity)
            await uow.outbox.add(
                OutboxEvent(
                    operation="upsert_entity",
                    aggregate_type="entity",
                    aggregate_id=entity.id,
                    investigation_id=inv.id,
                )
            )
        for rel in data.relationships:
            await uow.relationships.add(rel)
            await uow.outbox.add(
                OutboxEvent(
                    operation="upsert_relationship",
                    aggregate_type="relationship",
                    aggregate_id=rel.id,
                    investigation_id=inv.id,
                )
            )
        await uow.commit()
    sync = GraphSyncService(uow_factory, store, app_config.settings.graph)
    try:
        assert await sync.drain() == 14
        incremental = await store.subgraph(inv.id, None, 0.0, 1000)
        assert len(incremental.nodes) == 8
        assert len(incremental.edges) == 6

        assert await sync.rebuild(inv.id) == 14
        assert await store.subgraph(inv.id, None, 0.0, 1000) == incremental
    finally:
        await store.delete_investigation(inv.id)
    q = "MATCH (n:Entity {investigation_id: $inv}) RETURN count(n) AS c"
    assert await count(driver, q, inv=str(inv.id)) == 0
