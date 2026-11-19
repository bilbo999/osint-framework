"""arq worker wiring: job function, settings and lifecycle hooks."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID, uuid4

import httpx

from app.collectors.deps import DefaultDependencyFactory
from app.core.config import get_config
from app.domain import InvestigationStatus
from app.services.queue import RUN_INVESTIGATION_JOB
from app.workers.jobs import run_investigation
from app.workers.settings import JOB_TIMEOUT_GRACE_SECONDS, WorkerSettings, shutdown


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[UUID, Sequence[str] | None]] = []

    async def run(
        self, investigation_id: UUID, only: Sequence[str] | None = None
    ) -> InvestigationStatus:
        self.calls.append((investigation_id, only))
        return InvestigationStatus.COMPLETED_WITH_WARNINGS


async def test_job_runs_the_orchestrator_and_returns_the_status() -> None:
    runner = FakeRunner()
    investigation_id = uuid4()

    result = await run_investigation({"orchestrator": runner}, str(investigation_id), ["echo"])

    assert result == "completed_with_warnings"
    assert runner.calls == [(investigation_id, ["echo"])]


def test_worker_settings_register_the_job_under_the_name_the_queue_enqueues() -> None:
    assert [f.__name__ for f in WorkerSettings.functions] == [RUN_INVESTIGATION_JOB]
    assert WorkerSettings.functions == [run_investigation]


def test_worker_settings_are_safe_for_long_investigations() -> None:
    timeout = get_config().settings.execution.investigation_timeout_seconds
    assert timeout + JOB_TIMEOUT_GRACE_SECONDS <= WorkerSettings.job_timeout
    assert WorkerSettings.max_tries == 1  # a restart must not re-run (and duplicate) a job
    assert WorkerSettings.on_startup is not None
    assert WorkerSettings.on_shutdown is shutdown


async def test_shutdown_closes_the_shared_http_client() -> None:
    client = httpx.AsyncClient()
    ctx: dict[str, Any] = {"deps_factory": DefaultDependencyFactory(client, env={})}

    await shutdown(ctx)

    assert client.is_closed


async def test_shutdown_tolerates_a_partial_startup() -> None:
    await shutdown({})
