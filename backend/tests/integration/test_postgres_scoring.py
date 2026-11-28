"""Phase 7 scoring against a REAL PostgreSQL: migration 0003, JSON columns, FK behaviour.

Skipped unless OSINT_TEST_DATABASE_URL is set. The database is migrated up and DOWN (throw-away DB!):
    OSINT_TEST_DATABASE_URL=postgresql+asyncpg://osint:...@localhost:5432/osint_test
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.config import Config

from alembic import command
from app.collectors.registry import create_registry
from app.collectors.resilience import CollectorOutcome
from app.core.config import AppConfig
from app.core.settings import REPO_ROOT
from app.db.session import create_engine, create_session_factory
from app.db.uow import UnitOfWork
from app.domain import FindingType, Severity, TargetType
from app.domain.enums import CollectorRunStatus
from app.domain.score import FindingScoring
from app.schemas.investigation import TargetCreate
from app.scoring.confidence import ConfidenceService
from app.scoring.exposure import ExposureService
from app.services.investigations import InvestigationService
from app.services.persistence import FindingPersister
from tests.conftest import FIXED_NOW
from tests.fixtures.builders import make_source
from tests.unit.analyzers.builders import finding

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
def migrated() -> Iterator[Config]:
    cfg = _alembic()
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    yield cfg
    command.downgrade(cfg, "base")


@pytest.mark.usefixtures("migrated")
async def test_confidence_and_exposure_are_stored_on_postgres(app_config: AppConfig) -> None:
    engine = create_engine(TEST_URL)
    try:
        factory = create_session_factory(engine)

        def uow_factory() -> UnitOfWork:
            return UnitOfWork(factory)

        investigations = InvestigationService(uow_factory, clock=lambda: FIXED_NOW)
        persister = FindingPersister(
            uow_factory, app_config.settings.evidence, clock=lambda: FIXED_NOW
        )
        inv = await investigations.create("pg-scoring", None)
        target = await investigations.add_target(
            inv.id, TargetCreate(type=TargetType.DOMAIN, value="example.com")
        )
        findings = [
            finding(
                inv.id, FindingType.EMAIL, "jroe@example.com", source="dns", target_id=target.id
            ),
            finding(
                inv.id,
                FindingType.BREACH_EXPOSURE,
                "ExampleBreach",
                source="hibp",
                target_id=target.id,
                metadata={"older_than_5_years": True},
            ),
        ]
        await persister.persist(
            CollectorOutcome(
                collector="dns_records",
                target_id=target.id,
                status=CollectorRunStatus.SUCCESS,
                findings=findings,
                attempts=1,
                duration_seconds=0.1,
            ),
            [make_source("dns"), make_source("hibp")],
        )

        summary = await ConfidenceService(
            uow_factory, app_config.scoring, clock=lambda: FIXED_NOW
        ).run(inv.id)
        score = await ExposureService(
            uow_factory,
            app_config.scoring,
            app_config.scoring_hash,
            lambda: FIXED_NOW,
            discoverable=create_registry(app_config.collectors, REPO_ROOT).discoverable_types(),
        ).run(inv.id)

        assert summary.findings == 2
        async with uow_factory() as uow:
            stored = await uow.scores.latest_exposure(inv.id)
            scoring = await uow.findings.list_scoring(inv.id)
        assert stored == score  # scale columns, JSONB breakdown and snapshots included
        assert score is not None
        assert stored is not None
        assert score.scale_version is not None
        assert all(c.snapshot is not None for c in stored.contributions)
        # dns_records cannot discover emails or breaches: those rules only count by the union
        assert score.scale_basis is not None
        assert {"contact.email", "credential.breach"} <= set(
            score.scale_basis.extra_attainable_rules
        )
        assert score.normalized_total is not None
        assert score.normalized_total <= 100
        assert {s.severity for s in scoring.values()} == {Severity.MEDIUM, Severity.HIGH}
        assert all(s.breakdown is not None for s in scoring.values())
        assert {c.rule_id for c in score.contributions} >= {
            "contact.email",
            "credential.breach",
            "historical.old_breach",
        }

        # re-scoring overwrites the finding's columns in place (JSONB breakdown included)
        finding_id = next(iter(scoring))
        async with uow_factory() as uow:
            await uow.findings.update_scoring(
                [FindingScoring(finding_id=finding_id, confidence=0.5)]
            )
            await uow.commit()
        async with uow_factory() as uow:
            again = (await uow.findings.list_scoring(inv.id))[finding_id]
        assert again.confidence == 0.5
        assert again.breakdown is None
    finally:
        await engine.dispose()


def test_migration_roundtrip_includes_score_contributions() -> None:
    cfg = _alembic()
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    command.check(cfg)  # models and migrations agree (no drift)
    command.downgrade(cfg, "0007")  # ADR-029 columns out and back in (0008 is symmetric)
    command.upgrade(cfg, "head")
    command.check(cfg)
    command.downgrade(cfg, "0002")
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
