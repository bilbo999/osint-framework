"""DefaultDependencyFactory: shared client and API keys from the environment."""

from __future__ import annotations

import httpx
import pytest

from app.collectors.deps import DefaultDependencyFactory, load_environment
from app.core.config import AppConfig
from tests.fixtures.fakes import EchoCollector, Script, make_collector

KeyedCollector = make_collector("keyed", Script(), key_env="FAKE_SERVICE_API_KEY")


async def test_collectors_share_one_http_client_and_get_their_own_key() -> None:
    async with httpx.AsyncClient() as client:
        factory = DefaultDependencyFactory(client, env={"FAKE_SERVICE_API_KEY": " dummy-key "})

        keyed = factory(KeyedCollector)
        plain = factory(EchoCollector)

    assert keyed.http_client is plain.http_client is client
    assert keyed.api_key is not None
    assert keyed.api_key.get_secret_value() == "dummy-key"  # trimmed
    assert plain.api_key is None  # EchoCollector declares no api_key_env


@pytest.mark.parametrize("env", [{}, {"FAKE_SERVICE_API_KEY": ""}, {"FAKE_SERVICE_API_KEY": "  "}])
async def test_missing_or_blank_key_is_none(env: dict[str, str]) -> None:
    async with httpx.AsyncClient() as client:
        assert DefaultDependencyFactory(client, env=env)(KeyedCollector).api_key is None


async def test_key_never_appears_in_repr() -> None:
    async with httpx.AsyncClient() as client:
        deps = DefaultDependencyFactory(client, env={"FAKE_SERVICE_API_KEY": "dummy-key"})(
            KeyedCollector
        )
    assert "dummy-key" not in repr(deps)


async def test_synthetic_flag_and_clock_are_forwarded() -> None:
    async with httpx.AsyncClient() as client:
        factory = DefaultDependencyFactory(client, env={}, synthetic=True)
        assert factory(EchoCollector).synthetic is True
        assert factory(EchoCollector).clock().tzinfo is not None


async def test_create_builds_a_configured_client_and_aclose_releases_it(
    app_config: AppConfig,
) -> None:
    factory = DefaultDependencyFactory.create(app_config, env={})
    client = factory.http_client
    assert client.headers["user-agent"] == app_config.settings.http.user_agent
    # Never shorter than the longest collector timeout, so the executor's TIMEOUT fires first.
    assert client.timeout.read is not None
    assert client.timeout.read >= app_config.collectors.defaults.timeout_seconds

    await factory.aclose()
    assert client.is_closed


async def test_async_context_manager_closes_the_client(app_config: AppConfig) -> None:
    async with DefaultDependencyFactory.create(app_config, env={}) as factory:
        client = factory.http_client
        assert not client.is_closed
    assert client.is_closed


def test_load_environment_prefers_the_real_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OSINT_TEST_ONLY_VARIABLE", "from-process")
    env = load_environment()
    assert env["OSINT_TEST_ONLY_VARIABLE"] == "from-process"
