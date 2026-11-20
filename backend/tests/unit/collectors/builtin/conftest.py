"""Shared helpers for built-in collector tests (no network: fakes and respx only)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from uuid import UUID

import httpx
import pytest

from app.collectors.base import Collector, CollectorDependencies
from app.collectors.builtin import rdap_domain, rdap_ip
from app.core.config import AppConfig, CollectorConfig
from app.domain import Target, TargetSeeds, TargetType
from tests.conftest import FIXED_NOW


@pytest.fixture(autouse=True)
def _fresh_rdap_bootstrap_cache() -> None:
    rdap_domain.clear_bootstrap_cache()
    rdap_ip.clear_bootstrap_cache()


@pytest.fixture
async def http_client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture
def config_for(app_config: AppConfig) -> Callable[[str], CollectorConfig]:
    return app_config.collectors.resolve


def build[C: Collector](cls: type[C], config: CollectorConfig, **deps: object) -> C:
    return cls(config, CollectorDependencies(clock=lambda: FIXED_NOW, **deps))  # type: ignore[arg-type]


MakeTarget = Callable[..., Target]


@pytest.fixture
def make_target(investigation_id: UUID) -> MakeTarget:
    def factory(target_type: TargetType, value: str, seeds: TargetSeeds | None = None) -> Target:
        return Target(investigation_id=investigation_id, type=target_type, value=value, seeds=seeds)

    return factory
