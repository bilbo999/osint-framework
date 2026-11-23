"""M5 against a REAL PostgreSQL: the conditional expiry of a dead run (timestamps with time zone).

Skipped unless OSINT_TEST_DATABASE_URL is set. The database is migrated up and DOWN (throw-away DB!).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from alembic.config import Config

from alembic import command
from app.db.session import create_engine, create_session_factory
from app.db.uow import UnitOfWork
from app.domain.enums import InvestigationStatus
from app.services.investigations import RUN_EXPIRED_ACTION, InvestigationService
from tests.conftest import FIXED_NOW

TEST_URL = os.environ.get("OSINT_TEST_DATABASE_URL", "")
BACKEND_DIR = Path(__file__).resolve().parents[2]
LIMIT = timedelta(minutes=17)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_URL, reason="OSINT_TEST_DATABASE_URL not set"),
]


@pytest.fixture
def migrated() -> Iterator[None]:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic").replace("%", "%%"))
    cfg.attributes["database_url"] = TEST_URL
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    yield
    command.downgrade(cfg, "base")


@pytest.mark.usefixtures("migrated")
async def test_a_dead_run_is_expired_and_a_live_one_is_not() -> None:
    engine = create_engine(TEST_URL)
    try:
        factory = create_session_factory(engine)
        now = [FIXED_NOW]

        def uow_factory() -> UnitOfWork:
            return UnitOfWork(factory)

        service = InvestigationService(uow_factory, clock=lambda: now[0], stale_after=LIMIT)
        dead = await service.create("dead", None)
        async with uow_factory() as uow:
            await uow.investigations.set_status(dead.id, InvestigationStatus.RUNNING, now=now[0])
            await uow.commit()
        now[0] += LIMIT - timedelta(seconds=1)
        live = await service.create("live", None)
        async with uow_factory() as uow:
            await uow.investigations.set_status(live.id, InvestigationStatus.RUNNING, now=now[0])
            await uow.commit()
        now[0] += timedelta(seconds=2)

        assert await service.expire_stale_runs() == 1
        assert await service.expire_stale_runs() == 0

        async with uow_factory() as uow:
            after_dead = await uow.investigations.get(dead.id)
            after_live = await uow.investigations.get(live.id)
            events = await uow.audit.list_by_investigation(dead.id)
        assert after_dead is not None
        assert after_live is not None
        assert after_dead.status is InvestigationStatus.FAILED
        assert after_live.status is InvestigationStatus.RUNNING
        assert [e.action for e in events].count(RUN_EXPIRED_ACTION) == 1
    finally:
        await engine.dispose()
