"""Fixtures for the API tests (see `harness.py` for the app wiring)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

import pytest
from argon2 import PasswordHasher
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import security
from app.core.config import AppConfig
from app.db.uow import UnitOfWork
from tests.unit.api.harness import (
    BASE_URL,
    CSRF_HEADER,
    KEY_ENV,
    PASSWORD,
    Api,
    WallClock,
    build_api,
)

__all__ = ["BASE_URL", "CSRF_HEADER", "KEY_ENV", "PASSWORD", "Api", "WallClock"]


@pytest.fixture(autouse=True)
def fast_argon2(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cheap argon2 parameters: the algorithm is the same, tests just do not burn 100 ms each."""
    monkeypatch.setattr(
        security, "_HASHER", PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)
    )


@pytest.fixture
async def api(
    app_config: AppConfig,
    session_factory: async_sessionmaker[AsyncSession],
    uow_factory: Callable[[], UnitOfWork],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Api]:
    harness = build_api(app_config, session_factory, uow_factory, monkeypatch)
    try:
        yield harness
    finally:
        for client in harness._clients:
            await client.aclose()
