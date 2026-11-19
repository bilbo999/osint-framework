"""Job queues: arq adapter (fake pool) and in-process runner."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from arq.connections import ArqRedis

from app.domain import InvestigationStatus
from app.services.queue import RUN_INVESTIGATION_JOB, ArqJobQueue, InlineJobQueue, JobQueue


class FakePool:
    def __init__(self, job_id: str | None = "job-1") -> None:
        self.job_id = job_id
        self.calls: list[tuple[Any, ...]] = []

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((function, *args))
        if self.job_id is None:
            return None
        return SimpleNamespace(job_id=self.job_id)


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[UUID, Sequence[str] | None]] = []

    async def run(
        self, investigation_id: UUID, only: Sequence[str] | None = None
    ) -> InvestigationStatus:
        self.calls.append((investigation_id, only))
        return InvestigationStatus.COMPLETED


async def test_arq_queue_enqueues_the_job_with_serializable_arguments() -> None:
    pool = FakePool("abc")
    queue: JobQueue = ArqJobQueue(cast(ArqRedis, pool))
    investigation_id = uuid4()

    job_id = await queue.enqueue_investigation(investigation_id, only=("dns_records", "crtsh"))

    assert job_id == "abc"
    assert pool.calls == [(RUN_INVESTIGATION_JOB, str(investigation_id), ["dns_records", "crtsh"])]


async def test_arq_queue_without_filter_sends_none() -> None:
    pool = FakePool()
    investigation_id = uuid4()
    await ArqJobQueue(cast(ArqRedis, pool)).enqueue_investigation(investigation_id)
    assert pool.calls == [(RUN_INVESTIGATION_JOB, str(investigation_id), None)]


async def test_arq_queue_reports_a_refused_job() -> None:
    queue = ArqJobQueue(cast(ArqRedis, FakePool(job_id=None)))
    with pytest.raises(RuntimeError, match="refused"):
        await queue.enqueue_investigation(uuid4())


async def test_inline_queue_runs_the_investigation_before_returning() -> None:
    runner = FakeRunner()
    queue: JobQueue = InlineJobQueue(runner)
    investigation_id = uuid4()

    job_id = await queue.enqueue_investigation(investigation_id, only=["echo"])

    assert job_id.startswith("inline-")
    assert runner.calls == [(investigation_id, ["echo"])]
