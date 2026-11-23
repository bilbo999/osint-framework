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
from app.workers.jobs import expire_stale_runs, run_investigation, sync_graph
from app.workers.settings import WorkerSettings, job_timeout_seconds, shutdown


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
    assert [f.__name__ for f in WorkerSettings.functions] == [
        RUN_INVESTIGATION_JOB,
        "sync_graph",
        "expire_stale_runs",
    ]
    assert WorkerSettings.functions == [run_investigation, sync_graph, expire_stale_runs]


def test_worker_settings_are_safe_for_long_investigations() -> None:
    execution = get_config().settings.execution
    assert execution.investigation_timeout_seconds < WorkerSettings.job_timeout
    assert WorkerSettings.job_timeout == job_timeout_seconds()
    # arq stops the job before its run is declared dead: a live run is never expired.
    grace = WorkerSettings.job_timeout - execution.investigation_timeout_seconds
    assert 0 < grace < execution.stale_run_margin_seconds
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


class FakeSync:
    def __init__(self) -> None:
        self.calls = 0

    async def drain(self, max_batches: int | None = None) -> int:
        self.calls += 1
        return 7


async def test_sync_graph_job_drains_the_outbox() -> None:
    sync = FakeSync()
    assert await sync_graph({"graph_sync": sync}) == 7
    assert sync.calls == 1


async def test_sync_graph_job_is_a_noop_without_neo4j_configured() -> None:
    assert await sync_graph({}) == 0


def test_sync_graph_runs_periodically_using_the_configured_interval() -> None:
    job = next(j for j in WorkerSettings.cron_jobs if j.coroutine is sync_graph)
    interval = get_config().settings.graph.sync_interval_seconds
    assert job.second == set(range(0, 60, interval))


def test_stale_runs_are_expired_every_minute() -> None:
    job = next(j for j in WorkerSettings.cron_jobs if j.coroutine is expire_stale_runs)
    assert job.second == {0}
    assert job.unique


async def test_expire_stale_runs_job_delegates_to_the_service() -> None:
    class Service:
        async def expire_stale_runs(self) -> int:
            return 2

    assert await expire_stale_runs({"investigations": Service()}) == 2


async def test_shutdown_closes_the_graph_driver() -> None:
    class Driver:
        closed = False

        async def close(self) -> None:
            self.closed = True

    driver = Driver()
    await shutdown({"graph_driver": driver})
    assert driver.closed
