"""Liveness (`/health`) and readiness (`/health/ready`: PostgreSQL + Neo4j)."""

from typing import Literal

import sqlalchemy as sa
import structlog
from fastapi import APIRouter, Request, Response, status
from neo4j import AsyncDriver
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import __version__

router = APIRouter(tags=["health"])
log = structlog.get_logger(__name__)


class HealthResponse(BaseModel):
    status: Literal["ok"]
    version: str


class ReadinessResponse(BaseModel):
    status: Literal["ready", "unavailable"]
    checks: dict[str, Literal["ok", "fail"]]


@router.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(status="ok", version=__version__)


@router.get("/health/ready", response_model=ReadinessResponse)
async def ready(request: Request, response: Response) -> ReadinessResponse:
    """200 when every dependency answers; 503 otherwise, with the status of each one.

    Only dependency names and ok/fail are exposed (no error details).
    """
    checks: dict[str, Literal["ok", "fail"]] = {
        "database": "ok" if await _database_ok(request) else "fail",
        "graph": "ok" if await _graph_ok(request) else "fail",
    }
    healthy = all(v == "ok" for v in checks.values())
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(status="ready" if healthy else "unavailable", checks=checks)


async def _database_ok(request: Request) -> bool:
    factory: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "session_factory", None
    )
    if factory is None:
        return False
    try:
        async with factory() as session:
            await session.execute(sa.text("SELECT 1"))
        return True
    except Exception as exc:
        log.warning("readiness_database_check_failed", error=type(exc).__name__)
        return False


async def _graph_ok(request: Request) -> bool:
    driver: AsyncDriver | None = getattr(request.app.state, "graph_driver", None)
    if driver is None:
        return False
    try:
        await driver.verify_connectivity()
        return True
    except Exception as exc:
        log.warning("readiness_graph_check_failed", error=type(exc).__name__)
        return False
