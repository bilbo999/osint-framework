"""Dependency factory: builds `CollectorDependencies` for each collector class.

One shared `httpx.AsyncClient` (connection pooling, generic User-Agent) serves every
collector; each gets its own API key, read from the environment variable it declares in
`api_key_env`. Keys are wrapped in SecretStr and never stored in config, logs or findings.
The owner of the factory must close it (`aclose()` / `async with`) to release connections.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from types import TracebackType
from typing import Self

import httpx
from dotenv import dotenv_values
from pydantic import SecretStr

from app.collectors.base import Collector, CollectorDependencies
from app.collectors.dns import DnspythonResolver, DnsResolver
from app.collectors.http import build_http_client
from app.collectors.netguard import NetworkGuard, PublicNetworkGuard
from app.collectors.tls import SocketTlsFetcher, TlsFetcher
from app.core.config import AppConfig
from app.core.settings import REPO_ROOT


def _utc_now() -> datetime:
    return datetime.now(UTC)


def load_environment() -> dict[str, str]:
    """Process environment, with values from `.env` filling the gaps (the real environment wins).

    Collector API keys have arbitrary names (declared by each collector), so they cannot be
    modelled in `EnvSettings`; this reads them from the same files it does.
    """
    merged: dict[str, str] = {}
    for path in (REPO_ROOT / ".env", ".env"):
        merged.update({k: v for k, v in dotenv_values(path).items() if v is not None})
    merged.update(os.environ)
    return merged


class DefaultDependencyFactory:
    """Callable `type[Collector] -> CollectorDependencies` (the registry's `DependencyFactory`)."""

    def __init__(
        self,
        http_client: httpx.AsyncClient,
        *,
        env: Mapping[str, str] | None = None,
        synthetic: bool = False,
        clock: Callable[[], datetime] = _utc_now,
        dns_resolver: DnsResolver | None = None,
        tls_fetcher: TlsFetcher | None = None,
        network_guard: NetworkGuard | None = None,
    ) -> None:
        self._client = http_client
        self._dns_resolver = dns_resolver or DnspythonResolver()
        self._network_guard = network_guard or PublicNetworkGuard(self._dns_resolver)
        self._tls_fetcher = tls_fetcher or SocketTlsFetcher(self._network_guard)
        self._env = env if env is not None else load_environment()
        self._synthetic = synthetic
        self._clock = clock

    @classmethod
    def create(
        cls,
        config: AppConfig,
        *,
        env: Mapping[str, str] | None = None,
        synthetic: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> DefaultDependencyFactory:
        """Build the shared client. Its read timeout is the largest configured collector
        timeout, so the executor's (clearer) TIMEOUT outcome fires before httpx's."""
        timeouts = [config.collectors.defaults.timeout_seconds]
        timeouts += [
            o.timeout_seconds for o in config.collectors.collectors.values() if o.timeout_seconds
        ]
        client = build_http_client(
            config.settings.http, timeout_seconds=max(timeouts), transport=transport
        )
        dns_config = config.collectors.resolve("dns_records")
        raw_servers = dns_config.options.get("nameservers")
        nameservers = (
            [s for s in raw_servers if isinstance(s, str)] if isinstance(raw_servers, list) else []
        )
        return cls(
            client,
            env=env,
            synthetic=synthetic,
            dns_resolver=DnspythonResolver(nameservers, timeout=dns_config.timeout_seconds),
        )

    @property
    def http_client(self) -> httpx.AsyncClient:
        return self._client

    def __call__(self, collector_cls: type[Collector]) -> CollectorDependencies:
        return CollectorDependencies(
            http_client=self._client,
            api_key=self._api_key(collector_cls),
            clock=self._clock,
            synthetic=self._synthetic,
            dns_resolver=self._dns_resolver,
            tls_fetcher=self._tls_fetcher,
            network_guard=self._network_guard,
        )

    def _api_key(self, collector_cls: type[Collector]) -> SecretStr | None:
        env_name = collector_cls.api_key_env
        if env_name is None:
            return None
        value = self._env.get(env_name, "").strip()
        return SecretStr(value) if value else None

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()
