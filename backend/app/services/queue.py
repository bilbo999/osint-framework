"""Job queue abstraction (ADR-002): arq/Redis in production, in-process for tests and the CLI.

Both implementations run the same `InvestigationOrchestrator.run`; the API (Phase 8) only
depends on the `JobQueue` protocol. Marking the investigation QUEUED is the caller's job.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol
from uuid import UUID, uuid4

from arq.connections import ArqRedis, RedisSettings, create_pool

from app.services.orchestrator import InvestigationRunner

#: Name of the arq job function (`app.workers.jobs.run_investigation`).
RUN_INVESTIGATION_JOB = "run_investigation"


class JobQueue(Protocol):
    async def enqueue_investigation(
        self, investigation_id: UUID, only: Sequence[str] | None = None
    ) -> str:
        """Schedule an investigation run; returns the job id."""
        ...


class ArqJobQueue:
    """Enqueues `run_investigation` for a worker started with `app.workers.settings`."""

    def __init__(self, pool: ArqRedis) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, redis_url: str) -> ArqJobQueue:
        return cls(await create_pool(RedisSettings.from_dsn(redis_url)))

    async def enqueue_investigation(
        self, investigation_id: UUID, only: Sequence[str] | None = None
    ) -> str:
        # No fixed _job_id: arq keeps finished results for a while and would silently refuse
        # to enqueue a re-run of the same investigation.
        job = await self._pool.enqueue_job(
            RUN_INVESTIGATION_JOB, str(investigation_id), list(only) if only else None
        )
        if job is None:
            raise RuntimeError("arq refused to enqueue the investigation job")
        return job.job_id

    async def aclose(self) -> None:
        await self._pool.aclose()


class InlineJobQueue:
    """Runs the investigation in the calling task and returns when it has finished."""

    def __init__(self, runner: InvestigationRunner) -> None:
        self._runner = runner

    async def enqueue_investigation(
        self, investigation_id: UUID, only: Sequence[str] | None = None
    ) -> str:
        await self._runner.run(investigation_id, only)
        return f"inline-{uuid4()}"
