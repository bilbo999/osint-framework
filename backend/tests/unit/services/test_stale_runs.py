"""M5: a RUNNING investigation whose worker died is detected, expired and can be scanned again."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from app.core.config import AppConfig
from app.db.uow import UnitOfWork
from app.domain.enums import InvestigationStatus
from app.services.errors import InvestigationBusyError
from app.services.investigations import (
    RUN_EXPIRED_ACTION,
    InvestigationService,
    stale_after_of,
)
from tests.conftest import FIXED_NOW

LIMIT = timedelta(minutes=17)
STATUS = InvestigationStatus


class Clock:
    def __init__(self) -> None:
        self.now: datetime = FIXED_NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


class Queue:
    def __init__(self) -> None:
        self.jobs: list[UUID] = []

    async def enqueue_investigation(self, investigation_id: UUID, *_a: object) -> str:
        self.jobs.append(investigation_id)
        return "job"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def service(uow_factory: Callable[[], UnitOfWork], clock: Clock) -> InvestigationService:
    return InvestigationService(uow_factory, clock=clock, stale_after=LIMIT)


async def case_in(
    service: InvestigationService,
    uow_factory: Callable[[], UnitOfWork],
    clock: Clock,
    status: InvestigationStatus,
) -> UUID:
    investigation = await service.create("case", None)
    async with uow_factory() as uow:
        await uow.investigations.set_status(investigation.id, status, now=clock())
        await uow.commit()
    return investigation.id


async def status_of(uow_factory: Callable[[], UnitOfWork], investigation_id: UUID) -> object:
    async with uow_factory() as uow:
        investigation = await uow.investigations.get(investigation_id)
    assert investigation is not None
    return investigation.status


def test_the_limit_is_the_run_timeout_plus_the_margin(app_config: AppConfig) -> None:
    execution = app_config.settings.execution
    expected = execution.investigation_timeout_seconds + execution.stale_run_margin_seconds
    assert stale_after_of(execution) == timedelta(seconds=expected)
    assert execution.stale_run_margin_seconds > 0


async def test_only_runs_past_the_limit_are_expired(
    service: InvestigationService, uow_factory: Callable[[], UnitOfWork], clock: Clock
) -> None:
    old = await case_in(service, uow_factory, clock, STATUS.RUNNING)
    clock.advance(LIMIT - timedelta(seconds=1))
    recent = await case_in(service, uow_factory, clock, STATUS.RUNNING)
    clock.advance(timedelta(seconds=2))  # `old` is now 1 s past the limit, `recent` 1 s inside

    assert await service.expire_stale_runs() == 1

    assert await status_of(uow_factory, old) is STATUS.FAILED
    assert await status_of(uow_factory, recent) is STATUS.RUNNING
    async with uow_factory() as uow:
        (event,) = [
            e for e in await uow.audit.list_by_investigation(old) if e.action == RUN_EXPIRED_ACTION
        ]
    assert event.details["stale_after_seconds"] == LIMIT.total_seconds()
    assert await service.expire_stale_runs() == 0  # nothing left to expire


@pytest.mark.parametrize(
    "status",
    [
        STATUS.DRAFT,
        STATUS.QUEUED,  # may wait behind other jobs for a long time
        STATUS.COMPLETED,
        STATUS.COMPLETED_WITH_WARNINGS,
        STATUS.FAILED,
        STATUS.CLOSED,
    ],
)
async def test_other_statuses_are_never_touched(
    service: InvestigationService,
    uow_factory: Callable[[], UnitOfWork],
    clock: Clock,
    status: InvestigationStatus,
) -> None:
    investigation_id = await case_in(service, uow_factory, clock, status)
    clock.advance(timedelta(days=30))

    assert await service.expire_stale_runs() == 0

    assert await status_of(uow_factory, investigation_id) is status


async def test_a_run_that_finished_meanwhile_keeps_its_own_status(
    service: InvestigationService, uow_factory: Callable[[], UnitOfWork], clock: Clock
) -> None:
    """The update is conditional: an orchestrator that stored COMPLETED a moment before the
    sweep must not be overwritten with FAILED."""
    investigation_id = await case_in(service, uow_factory, clock, STATUS.RUNNING)
    clock.advance(LIMIT + timedelta(seconds=1))
    cutoff = clock() - LIMIT
    async with uow_factory() as uow:
        stale = await uow.investigations.list_running_since_before(cutoff)
        assert stale == [investigation_id]
        # ... the orchestrator finishes right here ...
        await uow.investigations.set_status(investigation_id, STATUS.COMPLETED, now=clock())
        assert not await uow.investigations.expire_run(investigation_id, cutoff=cutoff, now=clock())
        await uow.commit()

    assert await status_of(uow_factory, investigation_id) is STATUS.COMPLETED


async def test_without_a_limit_nothing_ever_expires(
    uow_factory: Callable[[], UnitOfWork], clock: Clock
) -> None:
    service = InvestigationService(uow_factory, clock=clock)  # `stale_after` not given
    investigation_id = await case_in(service, uow_factory, clock, STATUS.RUNNING)
    clock.advance(timedelta(days=30))

    assert await service.expire_stale_runs() == 0
    with pytest.raises(InvestigationBusyError):
        await service.request_scan(investigation_id, Queue(), known_collectors=[])


async def test_scanning_a_dead_run_expires_it_first_and_remembers_what_it_was(
    service: InvestigationService, uow_factory: Callable[[], UnitOfWork], clock: Clock
) -> None:
    investigation_id = await case_in(service, uow_factory, clock, STATUS.RUNNING)
    queue = Queue()

    clock.advance(LIMIT - timedelta(seconds=1))
    with pytest.raises(InvestigationBusyError):  # the worker may still be on it
        await service.request_scan(investigation_id, queue, known_collectors=[])
    clock.advance(timedelta(seconds=2))
    await service.request_scan(investigation_id, queue, known_collectors=[])

    assert queue.jobs == [investigation_id]
    assert await status_of(uow_factory, investigation_id) is STATUS.QUEUED
    async with uow_factory() as uow:
        actions = [e.action for e in await uow.audit.list_by_investigation(investigation_id)]
        requested = await uow.audit.latest_by_action(
            investigation_id, "investigation.scan_requested"
        )
    assert actions.count(RUN_EXPIRED_ACTION) == 1
    assert requested is not None
    assert requested.details["previous_status"] == "failed"


async def test_a_failed_enqueue_after_expiring_leaves_the_case_failed_not_running(
    service: InvestigationService, uow_factory: Callable[[], UnitOfWork], clock: Clock
) -> None:
    class Down:
        async def enqueue_investigation(self, *_a: object) -> str:
            raise ConnectionError("redis down")

    investigation_id = await case_in(service, uow_factory, clock, STATUS.RUNNING)
    clock.advance(LIMIT + timedelta(seconds=1))

    with pytest.raises(ConnectionError):
        await service.request_scan(investigation_id, Down(), known_collectors=[])

    assert await status_of(uow_factory, investigation_id) is STATUS.FAILED
