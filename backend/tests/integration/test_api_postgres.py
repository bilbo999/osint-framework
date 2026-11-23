"""Phase 8: the same CRUD / auth / scan flow against a REAL PostgreSQL (migration 0004 included).

Skipped unless OSINT_TEST_DATABASE_URL is set. The database is migrated up and DOWN (throw-away DB!):
    OSINT_TEST_DATABASE_URL=postgresql+asyncpg://osint:...@localhost:5432/osint_test
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from uuid import UUID

import pytest
from alembic.config import Config
from argon2 import PasswordHasher

from alembic import command
from app.core import security
from app.core.config import AppConfig
from app.db.session import create_engine, create_session_factory
from app.db.uow import UnitOfWork
from app.domain.enums import Role
from tests.unit.api.harness import PASSWORD, Api, build_api
from tests.unit.api.helpers import API, add_target, new_investigation, scan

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


@pytest.fixture
async def pg_api(
    migrated: Config, app_config: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Api]:
    monkeypatch.setattr(
        security, "_HASHER", PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    )
    engine = create_engine(TEST_URL)
    factory = create_session_factory(engine)
    harness = build_api(app_config, factory, lambda: UnitOfWork(factory), monkeypatch)
    try:
        yield harness
    finally:
        for client in harness._clients:
            await client.aclose()
        await engine.dispose()


async def test_the_whole_api_flow_on_postgres(pg_api: Api) -> None:
    api = pg_api
    analyst = await api.as_role(Role.ANALYST)
    admin = await api.as_role(Role.ADMIN)
    stranger = await api.as_role(Role.ANALYST)

    # CRUD + scan + results
    case = await new_investigation(analyst, "postgres case")
    await add_target(analyst, case["id"])
    accepted = await scan(analyst, case["id"], ["echo"])
    assert accepted["job_id"].startswith("inline-")
    path = f"{API}/investigations/{case['id']}"
    progress = (await analyst.get(f"{path}/progress")).json()
    assert progress["status"] == "completed"
    assert progress["collectors"][0]["findings"] == 1
    findings = (
        await analyst.get(f"{API}/findings", params={"investigation_id": case["id"]})
    ).json()
    assert findings["total"] == 1
    assert findings["items"][0]["confidence_factors"] is not None  # JSONB round trip
    evidence_id = findings["items"][0]["evidence_id"]
    assert (await analyst.get(f"{API}/evidence/{evidence_id}")).json()["content"]
    assert (await analyst.get(f"{API}/scores/{case['id']}")).status_code == 200
    export = (await analyst.get(f"{path}/export")).json()
    assert export["exposure_score"] is not None

    # Ownership: 404 for others, everything for admins (FK investigations.owner_id -> users.id)
    assert (await stranger.get(path)).status_code == 404
    assert (await admin.get(path)).status_code == 200
    assert (await analyst.get(f"{API}/investigations")).json()["total"] == 1

    # Collector overrides and encrypted API keys
    assert (
        await admin.patch(f"{API}/collectors/echo", json={"timeout_seconds": 9})
    ).status_code == 200
    secret = "pg-secret-key-0123456789"
    put = await admin.put(f"{API}/collectors/keyed/api-key", json={"api_key": secret})
    assert put.json()["api_key"]["source"] == "db"
    assert secret not in put.text
    audit = (await admin.get(f"{API}/audit", params={"limit": 500})).json()
    assert secret not in str(audit)
    assert {"auth.login_succeeded", "investigation.created", "collector.api_key_set"} <= {
        e["action"] for e in audit["items"]
    }

    # Full deletion, graph deletion queued
    assert (await analyst.delete(path)).status_code == 204
    async with api.uow_factory() as uow:
        assert await uow.findings.list_all(UUID(case["id"])) == []
        pending = await uow.outbox.list_pending(limit=50)
        assert any(e.operation == "delete_investigation" for e in pending)


async def test_login_and_user_constraints_on_postgres(pg_api: Api) -> None:
    api = pg_api
    user = await api.create_user(Role.VIEWER, "viewer@example.com")
    client = api.client()
    ok = await client.post(
        f"{API}/auth/login", json={"email": "VIEWER@example.com", "password": PASSWORD}
    )
    assert ok.status_code == 200
    from app.services.errors import UserExistsError

    with pytest.raises(UserExistsError):
        await api.users.create("viewer@example.com", PASSWORD, Role.ADMIN)
    assert user.role is Role.VIEWER
