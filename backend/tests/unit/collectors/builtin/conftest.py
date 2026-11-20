"""Shared helpers for built-in collector tests (no network: fakes and respx only)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from app.collectors.base import Collector, CollectorDependencies
from app.collectors.builtin.rdap_domain import clear_bootstrap_cache
from app.core.config import AppConfig, CollectorConfig
from tests.conftest import FIXED_NOW


@pytest.fixture(autouse=True)
def _fresh_rdap_bootstrap_cache() -> None:
    clear_bootstrap_cache()


@pytest.fixture
async def http_client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture
def config_for(app_config: AppConfig) -> Callable[[str], CollectorConfig]:
    return app_config.collectors.resolve


def build[C: Collector](cls: type[C], config: CollectorConfig, **deps: object) -> C:
    return cls(config, CollectorDependencies(clock=lambda: FIXED_NOW, **deps))  # type: ignore[arg-type]
