"""arq job functions. The orchestrator is built once per worker process (see settings.py)."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from app.graph.sync import GraphSyncService
from app.services.investigations import InvestigationService
from app.services.orchestrator import InvestigationRunner


async def run_investigation(
    ctx: dict[str, Any], investigation_id: str, only: list[str] | None = None
) -> str:
    """Run every enabled collector for the investigation; returns its final status value."""
    runner: InvestigationRunner = ctx["orchestrator"]
    status = await runner.run(UUID(investigation_id), only)
    return status.value


async def sync_graph(ctx: dict[str, Any]) -> int:
    """Drain the graph outbox into Neo4j; returns the number of events applied.

    Also run periodically (see WorkerSettings.cron_jobs), so events accumulated while Neo4j
    was down are applied once it is back. Never raises because the graph is unavailable.
    """
    sync: GraphSyncService | None = ctx.get("graph_sync")
    if sync is None:
        return 0  # NEO4J_PASSWORD not configured: the projection is disabled
    return await sync.drain()


async def expire_stale_runs(ctx: dict[str, Any]) -> int:
    """Mark FAILED the investigations whose RUNNING status outlived their worker (killed by an
    OOM, a SIGKILL, a lost machine); returns how many. Run periodically by every worker."""
    service: InvestigationService = ctx["investigations"]
    return await service.expire_stale_runs()
