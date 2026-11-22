"""`graph_store` runs every store-level test against the in-memory store AND real Neo4j.

The Neo4j variant is skipped unless OSINT_TEST_NEO4J_URI is set (credentials: NEO4J_USER /
NEO4J_PASSWORD from the environment or .env). Investigation ids are random, so tests never see
each other's data; each one deletes its own graph at the end.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from uuid import UUID

import pytest

from app.core.settings import EnvSettings
from app.graph.driver import create_driver
from app.graph.store import GraphStore, InMemoryGraphStore, Neo4jGraphStore

NEO4J_URI = os.environ.get("OSINT_TEST_NEO4J_URI", "")


@pytest.fixture(
    params=[
        "memory",
        pytest.param(
            "neo4j",
            marks=[
                pytest.mark.integration,
                pytest.mark.skipif(not NEO4J_URI, reason="OSINT_TEST_NEO4J_URI not set"),
            ],
        ),
    ]
)
async def graph_store(
    request: pytest.FixtureRequest, investigation_id: UUID
) -> AsyncIterator[GraphStore]:
    if request.param == "memory":
        yield InMemoryGraphStore()
        return
    env = EnvSettings()
    env.neo4j_uri = NEO4J_URI
    driver = create_driver(env)
    store = Neo4jGraphStore(driver)
    await store.ensure_schema()
    try:
        yield store
    finally:
        await store.delete_investigation(investigation_id)
        await driver.close()
