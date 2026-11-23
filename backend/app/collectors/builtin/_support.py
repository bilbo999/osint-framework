"""Helpers shared by the built-in collectors (not a collector itself)."""

from __future__ import annotations

import json
from typing import Any

import httpx
from pydantic import JsonValue

from app.analyzers.normalizers import normalize_domain
from app.collectors.base import CollectorDependencies
from app.collectors.dns import DnspythonResolver, DnsResolver
from app.collectors.errors import CollectorContractError, PermanentCollectorError
from app.collectors.http import mapped_http_errors, raise_for_status_mapped
from app.collectors.netguard import NetworkGuard, PublicNetworkGuard
from app.collectors.tls import SocketTlsFetcher, TlsFetcher
from app.domain.target import Target


def resolver_of(deps: CollectorDependencies) -> DnsResolver:
    return deps.dns_resolver or DnspythonResolver()


def network_guard_of(deps: CollectorDependencies) -> NetworkGuard:
    return deps.network_guard or PublicNetworkGuard(resolver_of(deps))


def tls_fetcher_of(deps: CollectorDependencies) -> TlsFetcher:
    return deps.tls_fetcher or SocketTlsFetcher(network_guard_of(deps))


def http_client_of(deps: CollectorDependencies) -> httpx.AsyncClient:
    if deps.http_client is None:
        raise PermanentCollectorError("no HTTP client available")
    return deps.http_client


def target_domain(target: Target) -> str:
    """Canonical hostname of a DOMAIN target (what every query is made with)."""
    return normalize_domain(target.value).value


def dumps(data: Any) -> str:
    """Deterministic JSON for Evidence.content."""
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def option_str(options: dict[str, JsonValue], key: str, default: str) -> str:
    value = options.get(key)
    return value if isinstance(value, str) and value else default


def option_int(options: dict[str, JsonValue], key: str, default: int) -> int:
    value = options.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def required_int(options: dict[str, JsonValue], key: str) -> int:
    """A numeric limit that `collectors.yaml` must state: no literal fallback lives in code."""
    value = options.get(key)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise CollectorContractError(f"option {key!r} must be an integer in collectors.yaml")


def option_bool(options: dict[str, JsonValue], key: str, default: bool) -> bool:
    value = options.get(key)
    return value if isinstance(value, bool) else default


async def get_json(
    client: httpx.AsyncClient, url: str, *, params: dict[str, str] | None = None
) -> tuple[httpx.Response, Any | None]:
    """GET `url`; returns (response, parsed JSON). 404 -> (response, None).

    429/5xx/other 4xx raise per the collector error taxonomy; an unparsable body is permanent.
    """
    with mapped_http_errors():
        response = await client.get(url, params=params)
    raise_for_status_mapped(response)
    if response.status_code == 404:
        return response, None
    try:
        return response, response.json()
    except ValueError as exc:
        raise PermanentCollectorError("invalid JSON in response") from exc


def canonical_serial(serial: int | str) -> str:
    """Certificate serial as lower-case hex of even length, so TLS and CT findings agree."""
    text = f"{serial:x}" if isinstance(serial, int) else serial.replace(":", "").strip().lower()
    return text if len(text) % 2 == 0 else f"0{text}"
