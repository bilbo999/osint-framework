# mypy: disable-error-code="no-untyped-call"
"""DnspythonResolver / SocketTlsFetcher adapters and their wiring in the dependency factory."""

from __future__ import annotations

import asyncio
from typing import Any

import dns.exception
import dns.resolver
import httpx
import pytest

from app.collectors.deps import DefaultDependencyFactory
from app.collectors.dns import DnspythonResolver
from app.collectors.errors import CollectorTimeoutError, TransientCollectorError
from app.collectors.tls import NoCertificateError, SocketTlsFetcher
from tests.fixtures.fake_dns import FakeResolver
from tests.fixtures.fake_guard import AllowAnyGuard
from tests.fixtures.fake_tls import FakeTlsFetcher
from tests.fixtures.fakes import EchoCollector


class _Rdata:
    def __init__(self, text: str, strings: list[bytes] | None = None) -> None:
        self._text = text
        if strings is not None:
            self.strings = strings

    def to_text(self) -> str:
        return self._text


class _Rrset:
    ttl = 60


class _Answer(list[_Rdata]):
    rrset = _Rrset()
    nameserver = "192.0.2.53"


def _patched(monkeypatch: pytest.MonkeyPatch, outcome: Any) -> DnspythonResolver:
    async def fake_resolve(self: Any, name: str, rdtype: str) -> Any:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr("dns.asyncresolver.Resolver.resolve", fake_resolve)
    return DnspythonResolver(["192.0.2.53"], timeout=1.0)


async def test_txt_chunks_are_concatenated(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = _Answer([_Rdata('"v=spf1 "', [b"v=spf1 ", b"-all"])])
    result = await _patched(monkeypatch, answer).resolve("example.com", "TXT")
    assert result.records == ["v=spf1 -all"]
    assert result.ttl == 60
    assert result.nameserver == "192.0.2.53"


async def test_other_types_use_text_form(monkeypatch: pytest.MonkeyPatch) -> None:
    result = await _patched(monkeypatch, _Answer([_Rdata("192.0.2.1")])).resolve("example.com", "A")
    assert result.records == ["192.0.2.1"]


@pytest.mark.parametrize("exc_type", [dns.resolver.NXDOMAIN, dns.resolver.NoAnswer])
async def test_nxdomain_and_noanswer_are_empty(
    monkeypatch: pytest.MonkeyPatch, exc_type: type[Exception]
) -> None:
    result = await _patched(monkeypatch, exc_type()).resolve("example.com", "A")
    assert result.records == []


async def test_timeout_and_servfail_are_transient(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(CollectorTimeoutError):
        await _patched(monkeypatch, dns.exception.Timeout()).resolve("example.com", "A")
    with pytest.raises(TransientCollectorError):
        await _patched(monkeypatch, dns.resolver.NoNameservers()).resolve("example.com", "A")


async def test_tls_fetcher_reports_non_tls_service_without_network() -> None:
    async def hang_up(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()  # accepts the connection, never speaks TLS

    server = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        with pytest.raises(NoCertificateError):
            await SocketTlsFetcher(AllowAnyGuard()).fetch_certificate("127.0.0.1", port, 5.0)
    finally:
        server.close()
        await server.wait_closed()


async def test_factory_injects_resolver_and_fetcher() -> None:
    resolver, fetcher = FakeResolver(), FakeTlsFetcher(b"")
    async with httpx.AsyncClient() as client:
        factory = DefaultDependencyFactory(
            client, env={}, dns_resolver=resolver, tls_fetcher=fetcher
        )
        deps = factory(EchoCollector)
        default = DefaultDependencyFactory(client, env={})(EchoCollector)
    assert deps.dns_resolver is resolver
    assert deps.tls_fetcher is fetcher
    assert isinstance(default.dns_resolver, DnspythonResolver)
    assert isinstance(default.tls_fetcher, SocketTlsFetcher)
