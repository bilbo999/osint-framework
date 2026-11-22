"""Neo4j `AsyncDriver` creation and shutdown.

One driver per process (it owns the connection pool); sessions are opened per operation by the
store. Close it in the FastAPI lifespan and in the arq worker shutdown.
"""

from __future__ import annotations

from neo4j import AsyncDriver, AsyncGraphDatabase

from app.core.settings import EnvSettings, get_env_settings


class GraphNotConfiguredError(RuntimeError):
    """NEO4J_PASSWORD is not set: the graph projection cannot run."""


def create_driver(env: EnvSettings | None = None) -> AsyncDriver:
    settings = env or get_env_settings()
    if settings.neo4j_password is None:
        raise GraphNotConfiguredError("NEO4J_PASSWORD is not set")
    return AsyncGraphDatabase.driver(
        settings.neo4j_uri,
        auth=(settings.neo4j_user, settings.neo4j_password.get_secret_value()),
    )


def create_driver_if_configured(env: EnvSettings | None = None) -> AsyncDriver | None:
    settings = env or get_env_settings()
    return None if settings.neo4j_password is None else create_driver(settings)


async def close_driver(driver: AsyncDriver | None) -> None:
    if driver is not None:
        await driver.close()
