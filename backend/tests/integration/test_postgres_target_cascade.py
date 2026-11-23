"""M4 against a REAL PostgreSQL: migration 0007 and the cascade it installs.

Skipped unless OSINT_TEST_DATABASE_URL is set. The database is migrated up and DOWN (throw-away DB!).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from uuid import UUID

import pytest
import sqlalchemy as sa
from alembic.config import Config

from alembic import command
from app.collectors.resilience import CollectorOutcome
from app.core.config import AppConfig
from app.db.session import create_engine, create_session_factory
from app.db.uow import UnitOfWork
from app.domain import TargetType
from app.domain.enums import CollectorRunStatus, ProvenanceKind
from app.domain.target import Target
from app.schemas.investigation import TargetCreate
from app.services.investigations import InvestigationService
from app.services.persistence import FindingPersister
from tests.conftest import FIXED_NOW
from tests.fixtures.builders import make_evidence, make_finding, make_source

TEST_URL = os.environ.get("OSINT_TEST_DATABASE_URL", "")
BACKEND_DIR = Path(__file__).resolve().parents[2]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_URL, reason="OSINT_TEST_DATABASE_URL not set"),
]


def _alembic() -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic").replace("%", "%%"))
    cfg.attributes["database_url"] = TEST_URL
    return cfg


@pytest.fixture
def at_0006() -> Iterator[Config]:
    cfg = _alembic()
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "0006")
    yield cfg
    command.downgrade(cfg, "base")


async def _store(
    uow_factory: Callable[[], UnitOfWork],
    app_config: AppConfig,
    investigation_id: UUID,
    target: Target,
    value: str,
) -> tuple[UUID, UUID]:
    persister = FindingPersister(uow_factory, app_config.settings.evidence, clock=lambda: FIXED_NOW)
    evidence = make_evidence(investigation_id)
    finding = make_finding(
        investigation_id,
        evidence=evidence,
        target_id=target.id,
        value=value,
        provenance_kind=ProvenanceKind.OBSERVED,
    )
    outcome = CollectorOutcome(
        collector="dns_records",
        target_id=target.id,
        status=CollectorRunStatus.SUCCESS,
        findings=[finding],
        attempts=1,
    )
    await persister.persist(outcome, [make_source("dns")])
    return finding.id, evidence.id


async def test_leftovers_of_removed_targets_are_cleaned_and_the_cascade_is_installed(
    at_0006: Config, app_config: AppConfig
) -> None:
    engine = create_engine(TEST_URL)
    try:
        factory = create_session_factory(engine)

        def uow_factory() -> UnitOfWork:
            return UnitOfWork(factory)

        service = InvestigationService(uow_factory, clock=lambda: FIXED_NOW)
        inv = await service.create("pg-cascade", None)
        removed = await service.add_target(
            inv.id, TargetCreate(type=TargetType.DOMAIN, value="gone.example.com")
        )
        kept = await service.add_target(
            inv.id, TargetCreate(type=TargetType.DOMAIN, value="kept.example.com")
        )
        orphan_id, orphan_evidence = await _store(
            uow_factory, app_config, inv.id, removed, "192.0.2.7"
        )
        kept_id, kept_evidence = await _store(uow_factory, app_config, inv.id, kept, "192.0.2.8")

        # The old behaviour (0006): removing the target leaves its finding with target_id NULL.
        async with engine.begin() as conn:
            await conn.execute(sa.text("DELETE FROM targets WHERE id = :id"), {"id": removed.id})
        async with uow_factory() as uow:
            left = await uow.findings.get(orphan_id)
        assert left is not None
        assert left.target_id is None

        await asyncio.to_thread(command.upgrade, at_0006, "head")  # alembic runs its own loop

        async with uow_factory() as uow:
            assert await uow.findings.get(orphan_id) is None  # leftover purged
            assert await uow.evidence.get(orphan_evidence) is None  # and its evidence
            assert await uow.findings.get(kept_id) is not None
            assert await uow.evidence.get(kept_evidence) is not None

        # From now on the database itself removes a target's findings (and its pivot children).
        async with uow_factory() as uow:
            child = Target(
                investigation_id=inv.id,
                type=TargetType.DOMAIN,
                value="child.example.com",
                parent_target_id=kept.id,
                pivot_depth=1,
                created_at=FIXED_NOW,
            )
            await uow.targets.add(child)
            await uow.commit()
        async with engine.begin() as conn:
            await conn.execute(sa.text("DELETE FROM targets WHERE id = :id"), {"id": kept.id})
        async with uow_factory() as uow:
            assert await uow.findings.get(kept_id) is None
            assert await uow.targets.get(child.id) is None
    finally:
        await engine.dispose()
