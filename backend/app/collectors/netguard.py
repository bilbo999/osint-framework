"""Destination guard: collectors that contact a host the USER chose only reach public addresses.

A URL or domain typed into an investigation is untrusted input. Without a guard, a `url` target
such as `http://169.254.169.254/` or `http://127.0.0.1:8000/` would make the worker query the
cloud metadata service or an internal API on the analyst's behalf (SSRF, SPECS.md §33).

`PublicNetworkGuard.resolve_public(host)` resolves the host (A and AAAA through the injected
`DnsResolver`) and refuses it when ANY address is not globally routable, or when it does not
resolve at all (fail closed: `2130706433` or `0x7f.1` are not DNS names, yet some stacks would
read them as 127.0.0.1). It returns the validated address, and the caller CONNECTS TO THAT ADDRESS
(`guarded_get` for HTTP, `SocketTlsFetcher` for TLS) instead of letting the stack resolve the name a
second time, which would let a hostile DNS server answer "public" to the check and "127.0.0.1" to the
connection (DNS rebinding).

Not covered: an HTTP proxy configured through the environment resolves names itself.
"""

from __future__ import annotations

import ipaddress
from typing import Protocol

import httpx

from app.collectors.dns import DnsResolver
from app.collectors.errors import TargetInputError

#: Address families asked of the resolver, in order of preference.
_RECORD_TYPES = ("A", "AAAA")
_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")


class NonPublicDestinationError(TargetInputError):
    """The target points at an address the framework will not contact (private, loopback,
    link-local, reserved...) or at a name that does not resolve."""


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 one tunnels (mapped, 6to4, NAT64), which is what is reached."""
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip in _NAT64_PREFIX:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def is_public_address(address: str) -> bool:
    """True for a globally routable unicast IP literal; False for anything else (also text that
    is not an IP address)."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = _embedded_ipv4(ip)
        if embedded is not None:
            ip = embedded
    return ip.is_global and not ip.is_multicast


class NetworkGuard(Protocol):
    async def resolve_public(self, host: str) -> str:
        """The public IP address to connect to for `host`.

        Raises NonPublicDestinationError when any address of the host is not public or the host
        does not resolve; resolver failures (timeout, SERVFAIL) propagate as transient errors.
        """
        ...


class PublicNetworkGuard:
    def __init__(self, resolver: DnsResolver) -> None:
        self._resolver = resolver

    async def resolve_public(self, host: str) -> str:
        name = host.strip().strip("[]").rstrip(".").lower()
        if not name:
            raise NonPublicDestinationError("empty host")
        try:
            ipaddress.ip_address(name)
        except ValueError:
            addresses = await self._lookup(name)
        else:
            addresses = [name]
        if not addresses:
            raise NonPublicDestinationError("host does not resolve to a public address")
        if not all(is_public_address(a) for a in addresses):
            raise NonPublicDestinationError("destination is not a public address")
        return addresses[0]

    async def _lookup(self, name: str) -> list[str]:
        found: list[str] = []
        for rdtype in _RECORD_TYPES:
            answer = await self._resolver.resolve(name, rdtype)
            found.extend(r.strip() for r in answer.records if r.strip())
        return found


async def guarded_get(
    client: httpx.AsyncClient,
    guard: NetworkGuard,
    url: str,
    *,
    stream: bool = False,
    extensions: dict[str, object] | None = None,
) -> httpx.Response:
    """One GET to `url` without following redirects, connecting only to a validated public IP.

    The request is sent to the address `guard` returned, with the original `Host` header and TLS
    server name, so certificates are still verified against the real host name. The caller must
    call it again (and so re-validate) for every redirect. `response.url` shows the pinned
    address: keep the URL you asked for.
    """
    target = httpx.URL(url)
    host = target.host
    address = await guard.resolve_public(host)
    request_extensions: dict[str, object] = dict(extensions or {})
    if address != host:
        request_extensions["sni_hostname"] = host
    request = client.build_request(
        "GET",
        target.copy_with(host=address),
        headers={"Host": target.netloc.decode("ascii")},
        extensions=request_extensions,
    )
    return await client.send(request, stream=stream, follow_redirects=False)
