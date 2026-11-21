"""CorrelationService against a REAL PostgreSQL (JSONB columns, server defaults, unique edges).

Skipped unless OSINT_TEST_DATABASE_URL is set. The database is migrated up and DOWN (throw-away DB!):
    OSINT_TEST_DATABASE_URL=postgresql+asyncpg://osint:...@localhost:5432/osint_test
"""

from __future__ import annotations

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
from app.domain import EntityType, FindingType, ProvenanceKind, RelationType, TargetType
from app.domain.entity import Conflict
from app.domain.enums import CollectorRunStatus
from app.domain.records import Entity, Relationship
from app.schemas.investigation import TargetCreate
from app.services.correlation import CorrelationService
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
async def test_correlation_is_stored_and_idempotent_on_postgres(app_config: AppConfig) -> None:
    engine = create_engine(TEST_URL)
    try:
        factory = create_session_factory(engine)

        def uow_factory() -> UnitOfWork:
            return UnitOfWork(factory)

        investigations = InvestigationService(uow_factory, clock=lambda: FIXED_NOW)
        persister = FindingPersister(
            uow_factory, app_config.settings.evidence, clock=lambda: FIXED_NOW
        )
        service = CorrelationService(
            uow_factory, app_config.settings.entity_resolution, clock=lambda: FIXED_NOW
        )

        inv = await investigations.create("pg-correlation", None)
        target = await investigations.add_target(
            inv.id, TargetCreate(type=TargetType.DOMAIN, value="example.com")
        )
        t = target.id
        ft = FindingType
        findings = [
            finding(inv.id, ft.PERSON_NAME, "John Smith", source="user_seed", target_id=t),
            finding(inv.id, ft.EMAIL, "john.smith@gmail.com", source="gravatar", target_id=t),
            finding(inv.id, ft.USERNAME, "johnsmith", source="github", target_id=t),
            finding(
                inv.id,
                ft.IP_ADDRESS,
                "192.0.2.10",
                source="dns",
                target_id=t,
                hint=(EntityType.DOMAIN, "example.com", RelationType.RESOLVES_TO),
            ),
            finding(
                inv.id,
                ft.DOMAIN_REGISTRATION,
                "example.com",
                source="rdap",
                target_id=t,
                metadata={"registrar": "Example Registrar, Inc."},
            ),
            finding(
                inv.id,
                ft.DOMAIN_REGISTRATION,
                "example.com",
                source="whois_mirror",
                target_id=t,
                metadata={"registrar": "Other Registrar LLC"},
            ),
        ]
        sources = [make_source(name) for name in sorted({f.source for f in findings})]
        await persister.persist(
            CollectorOutcome(
                collector="dns_records",
                target_id=t,
                status=CollectorRunStatus.SUCCESS,
                findings=findings,
                attempts=1,
                duration_seconds=0.1,
            ),
            sources,
        )

        await service.run(inv.id)
        first = await _state(uow_factory, inv.id)
        await service.run(inv.id)
        second = await _state(uow_factory, inv.id)

        assert second == first  # idempotent on a real database too
        entities, relationships, conflicts, outbox = first
        assert len(entities) == 5  # person, email, username, domain (implied), ip
        assert {r.type for r in relationships} >= {
            RelationType.RESOLVES_TO,
            RelationType.POSSIBLY_SAME_AS,
        }
        assert all(
            r.provenance_kind is ProvenanceKind.CORRELATED
            for r in relationships
            if r.type is RelationType.POSSIBLY_SAME_AS
        )
        assert [c.attribute for c in conflicts] == ["registrar"]
        assert len(outbox) == len(entities) + len(relationships)

        # the JSONB columns really hold structured data, queryable with PostgreSQL operators
        async with engine.connect() as conn:
            scored = await conn.scalar(
                sa.text(
                    "SELECT count(*) FROM relationships "
                    "WHERE type = 'POSSIBLY_SAME_AS' AND metadata->'match_score' ? 'features'"
                )
            )
        assert scored == sum(1 for r in relationships if r.type is RelationType.POSSIBLY_SAME_AS)
    finally:
        await engine.dispose()


async def _state(
    uow_factory: Callable[[], UnitOfWork], inv: UUID
) -> tuple[list[Entity], list[Relationship], list[Conflict], list[tuple[str, UUID]]]:
    async with uow_factory() as uow:
        events = await uow.outbox.list_by_investigation(inv)
        return (
            await uow.entities.list_all(inv),
            await uow.relationships.list_all(inv),
            await uow.conflicts.list_by_investigation(inv),
            [(e.operation, e.aggregate_id) for e in events],
        )
