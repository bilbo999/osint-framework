"""Idempotent Neo4j schema (constraints and indexes)."""

from __future__ import annotations

from neo4j import AsyncDriver

from app.graph.cypher import schema_statements


async def ensure_schema(driver: AsyncDriver) -> None:
    """Safe to run on every start: every statement is `IF NOT EXISTS`."""
    for statement in schema_statements():
        async with driver.session() as session:
            await session.run(statement)
