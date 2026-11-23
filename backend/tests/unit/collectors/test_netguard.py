"""M2: collectors never contact a non-public destination chosen by the user (SSRF)."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import httpx
import pytest

from app.collectors.errors import TargetInputError, TransientCollectorError
from app.collectors.netguard import (
    NonPublicDestinationError,
    PublicNetworkGuard,
    guarded_get,
    is_public_address,
)
from app.collectors.tls import SocketTlsFetcher
from tests.fixtures.fake_dns import FakeResolver
from tests.fixtures.fake_guard import PUBLIC_TEST_IP

NON_PUBLIC = [
    "127.0.0.1",
    "127.1.2.3",
    "10.0.0.5",
    "172.16.0.1",
    "192.168.1.1",
    "169.254.169.254",  # cloud metadata
    "100.64.0.1",  # carrier-grade NAT
    "0.0.0.0",  # noqa: S104 - an address under test, not a bind
    "192.0.2.1",  # reserved for documentation
    "224.0.0.1",  # multicast
    "255.255.255.255",
    "::1",
    "fe80::1",
    "fc00::1",
    "::",
    "::ffff:127.0.0.1",  # IPv4-mapped loopback
    "::ffff:10.0.0.1",
    "2002:7f00:1::",  # 6to4 wrapping 127.0.0.1
    "64:ff9b::a00:1",  # NAT64 wrapping 10.0.0.1
    "not-an-ip",
    "",
]


@pytest.mark.parametrize("address", NON_PUBLIC)
def test_non_public_addresses_are_refused(address: str) -> None:
    assert not is_public_address(address)


@pytest.mark.parametrize("address", [PUBLIC_TEST_IP, "8.8.8.8", "2606:4700:4700::1111"])
def test_public_addresses_pass(address: str) -> None:
    assert is_public_address(address)


def guard(
    zone: Mapping[tuple[str, str], list[str] | Exception] | None = None,
) -> PublicNetworkGuard:
    return PublicNetworkGuard(FakeResolver(dict(zone) if zone else None))


@pytest.mark.parametrize("literal", ["127.0.0.1", "169.254.169.254", "[::1]", "10.1.2.3"])
async def test_ip_literals_are_checked_without_any_dns_query(literal: str) -> None:
    resolver = FakeResolver()
    with pytest.raises(NonPublicDestinationError):
        await PublicNetworkGuard(resolver).resolve_public(literal)
    assert resolver.queries == []


async def test_a_public_literal_is_returned_as_it_is() -> None:
    assert await guard().resolve_public(PUBLIC_TEST_IP) == PUBLIC_TEST_IP


async def test_a_name_resolving_to_a_public_address_returns_it() -> None:
    zone = {("example.com", "A"): [PUBLIC_TEST_IP]}
    assert await guard(zone).resolve_public("Example.com.") == PUBLIC_TEST_IP


@pytest.mark.parametrize(
    "zone",
    [
        {("internal.example.com", "A"): ["10.0.0.7"]},
        {("internal.example.com", "A"): ["127.0.0.1"]},
        {("internal.example.com", "AAAA"): ["::1"]},
        # One public record does not excuse a private one: the client could pick either.
        {("internal.example.com", "A"): [PUBLIC_TEST_IP, "192.168.0.9"]},
    ],
)
async def test_a_name_with_any_non_public_address_is_refused(
    zone: Mapping[tuple[str, str], list[str] | Exception],
) -> None:
    with pytest.raises(NonPublicDestinationError):
        await guard(zone).resolve_public("internal.example.com")


@pytest.mark.parametrize("host", ["localhost", "2130706433", "0x7f.1", "nowhere.example.com"])
async def test_a_name_that_does_not_resolve_is_refused(host: str) -> None:
    """Fail closed: `2130706433` is not a DNS name but some stacks read it as 127.0.0.1."""
    with pytest.raises(NonPublicDestinationError, match="does not resolve"):
        await guard().resolve_public(host)


async def test_resolver_failures_stay_transient() -> None:
    zone = {("example.com", "A"): TransientCollectorError("servfail")}
    with pytest.raises(TransientCollectorError):
        await guard(zone).resolve_public("example.com")


def test_a_refused_destination_is_the_targets_fault_not_the_sources() -> None:
    assert issubclass(NonPublicDestinationError, TargetInputError)


# ------------------------------------------------------------------------------ guarded_get
async def test_the_request_goes_to_the_validated_address_with_the_original_host_name() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text="ok")

    zone = {("example.com", "A"): [PUBLIC_TEST_IP]}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        response = await guarded_get(client, guard(zone), "https://example.com:8443/a?b=1")

    (request,) = seen
    assert request.url.host == PUBLIC_TEST_IP  # no second resolution can redirect it
    assert request.url.port == 8443
    assert request.url.raw_path == b"/a?b=1"
    assert request.headers["host"] == "example.com:8443"
    assert request.extensions["sni_hostname"] == "example.com"  # TLS is verified against the name
    assert response.status_code == 200


async def test_an_ip_literal_url_is_not_given_a_server_name() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await guarded_get(client, guard(), f"http://{PUBLIC_TEST_IP}/")

    assert "sni_hostname" not in seen[0].extensions


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/api/v1/health",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://localhost/",
        "http://2130706433/",
    ],
)
async def test_nothing_is_sent_to_a_non_public_destination(url: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not run
        raise AssertionError("a request reached the transport")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(NonPublicDestinationError):
            await guarded_get(client, guard(), url)


# ----------------------------------------------------------------------------------- TLS
async def test_tls_fetcher_refuses_a_private_destination_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never(*_a: Any, **_k: Any) -> Any:  # pragma: no cover - must not run
        raise AssertionError("a connection was opened")

    monkeypatch.setattr(asyncio, "open_connection", never)
    fetcher = SocketTlsFetcher(guard({("intranet.example.com", "A"): ["10.0.0.4"]}))

    for host in ("127.0.0.1", "169.254.169.254", "intranet.example.com"):
        with pytest.raises(NonPublicDestinationError):
            await fetcher.fetch_certificate(host, 443, 5.0)


async def test_tls_fetcher_connects_to_the_validated_address_not_to_the_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, int, str | None]] = []

    async def fake_open(host: str, port: int, **kwargs: Any) -> Any:
        calls.append((host, port, kwargs.get("server_hostname")))
        raise ConnectionRefusedError

    monkeypatch.setattr(asyncio, "open_connection", fake_open)
    fetcher = SocketTlsFetcher(guard({("example.com", "A"): [PUBLIC_TEST_IP]}))

    with pytest.raises(Exception, match="no TLS certificate"):
        await fetcher.fetch_certificate("example.com", 443, 5.0)

    assert calls == [(PUBLIC_TEST_IP, 443, "example.com")]  # SNI/validation still use the name


async def test_the_default_fetcher_guards_with_the_real_rules() -> None:
    """No injected guard: loopback is refused even if something listens there."""
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        with pytest.raises(NonPublicDestinationError):
            await SocketTlsFetcher().fetch_certificate("127.0.0.1", port, 5.0)
    finally:
        server.close()
        await server.wait_closed()
