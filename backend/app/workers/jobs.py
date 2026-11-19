"""arq job functions. The orchestrator is built once per worker process (see settings.py)."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from app.services.orchestrator import InvestigationRunner


async def run_investigation(
    ctx: dict[str, Any], investigation_id: str, only: list[str] | None = None
) -> str:
    """Run every enabled collector for the investigation; returns its final status value."""
    runner: InvestigationRunner = ctx["orchestrator"]
    status = await runner.run(UUID(investigation_id), only)
    return status.value
