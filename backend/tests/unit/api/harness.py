"""API test harness: the real app, an inline job queue and fake collectors (any database).

No network, no Redis, no Neo4j: the graph is the in-memory store and the queue runs the real
orchestrator in-process with scripted collectors.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.collectors.base import CollectorDependencies
from app.collectors.registry import CollectorRegistry
from app.collectors.resilience import (
    CircuitBreakerRegistry,
    DefaultResilientExecutor,
    InMemoryRateLimiter,
)
from app.core.config import AppConfig
from app.db.uow import UnitOfWork
from app.domain.auth import User
from app.domain.enums import Role
from app.graph.store import InMemoryGraphStore
from app.main import create_app
from app.scoring.confidence import ConfidenceService
from app.scoring.exposure import ExposureService
from app.services.correlation import CorrelationService
from app.services.orchestrator import InvestigationOrchestrator
from app.services.persistence import FindingPersister
from app.services.queue import InlineJobQueue
from app.services.users import UserService
from tests.fixtures.fakes import Script, execution_config, make_collector

PASSWORD = "correct horse battery staple"
KEY_ENV = "OSINT_TEST_API_KEY"
CSRF_HEADER = "X-CSRF-Token"
BASE_URL = "https://test"  # Secure cookies are only sent over https
START = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)


class WallClock:
    """Controllable UTC clock for sessions, tokens and audit timestamps."""

    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@dataclass
class Api:
    app: FastAPI
    clock: WallClock
    uow_factory: Callable[[], UnitOfWork]
    config: AppConfig
    graph: InMemoryGraphStore
    env: dict[str, str]
    encryption_key: str
    users: UserService
    _clients: list[AsyncClient] = field(default_factory=list)
    _count: int = 0

    def client(self, **kwargs: Any) -> AsyncClient:
        client = AsyncClient(transport=ASGITransport(app=self.app), base_url=BASE_URL, **kwargs)
        self._clients.append(client)
        return client

    async def create_user(self, role: Role = Role.ANALYST, email: str | None = None) -> User:
        self._count += 1
        return await self.users.create(
            email or f"{role.value}{self._count}@example.com", PASSWORD, role
        )

    async def login(self, user: User) -> AsyncClient:
        """A client with a real session cookie and the CSRF header already set."""
        client = self.client()
        response = await client.post(
            "/api/v1/auth/login", json={"email": user.email, "password": PASSWORD}
        )
        assert response.status_code == 200, response.text
        client.headers[CSRF_HEADER] = response.json()["csrf_token"]
        return client

    async def as_role(self, role: Role = Role.ANALYST) -> AsyncClient:
        return await self.login(await self.create_user(role))

    async def audit(self, **filters: Any) -> list[Any]:
        async with self.uow_factory() as uow:
            events, _ = await uow.audit.search(limit=500, **filters)
        return events


def build_api(
    app_config: AppConfig,
    session_factory: async_sessionmaker[AsyncSession],
    uow_factory: Callable[[], UnitOfWork],
    monkeypatch: pytest.MonkeyPatch,
) -> Api:
    config = execution_config(app_config)
    clock = WallClock()
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(
        "app.api.deps.get_env_settings",
        lambda: SimpleNamespace(encryption_key=SecretStr(key), redis_url="redis://unused"),
    )
    registry = CollectorRegistry()
    registry.register(make_collector("echo", Script()))
    registry.register(make_collector("keyed", Script(), key_env=KEY_ENV))
    orchestrator = InvestigationOrchestrator(
        registry=registry,
        executor=DefaultResilientExecutor(InMemoryRateLimiter(), CircuitBreakerRegistry()),
        persister=FindingPersister(uow_factory, config.settings.evidence, clock=clock),
        uow_factory=uow_factory,
        deps_factory=lambda _cls: CollectorDependencies(clock=clock),
        config=config,
        clock=clock,
        correlation=CorrelationService(uow_factory, config.settings.entity_resolution),
        confidence=ConfidenceService(uow_factory, config.scoring, clock),
        exposure=ExposureService(
            uow_factory,
            config.scoring,
            config.scoring_hash,
            clock,
            discoverable=registry.discoverable_types(),
        ),
    )
    application = create_app(config)
    graph = InMemoryGraphStore()
    env: dict[str, str] = {}
    application.state.session_factory = session_factory
    application.state.clock = clock
    application.state.registry = registry
    application.state.job_queue = InlineJobQueue(orchestrator)
    application.state.graph_store = graph
    application.state.env_provider = lambda: env
    harness = Api(
        app=application,
        clock=clock,
        uow_factory=uow_factory,
        config=config,
        graph=graph,
        env=env,
        encryption_key=key,
        users=UserService(uow_factory, config.settings.security, clock),
    )
    return harness
