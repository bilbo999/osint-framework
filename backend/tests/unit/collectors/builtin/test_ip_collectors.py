"""reverse_dns, rdap_ip, cymru_asn and geoip_maxmind (no network: fakes and respx)."""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from app.collectors.adapters.geoip import MaxMindReader, MockGeoIpReader
from app.collectors.base import CollectorDependencies
from app.collectors.builtin.cymru_asn import CymruAsnCollector, origin_query
from app.collectors.builtin.geoip_maxmind import GeoIpMaxmindCollector
from app.collectors.builtin.rdap_ip import RdapIpCollector
from app.collectors.builtin.reverse_dns import ReverseDnsCollector
from app.collectors.errors import (
    PermanentCollectorError,
    RateLimitedError,
    TransientCollectorError,
)
from app.core.config import CollectorConfig
from app.domain import FindingType, ProvenanceKind, RelationType, TargetType
from tests.conftest import FIXED_NOW, FIXTURES_DIR
from tests.fixtures.fake_dns import FakeResolver
from tests.unit.collectors.builtin.conftest import MakeTarget, build

Config = Callable[[str], CollectorConfig]


def load(name: str) -> Any:
    return json.loads((FIXTURES_DIR / "responses" / name).read_text(encoding="utf-8"))


# ------------------------------------------------------------------------------ reverse_dns
async def test_reverse_dns(config_for: Config, make_target: MakeTarget) -> None:
    target = make_target(TargetType.IP_ADDRESS, "192.0.2.1")
    resolver = FakeResolver({("1.2.0.192.in-addr.arpa", "PTR"): ["Host-1.Example.com."]})
    c = build(ReverseDnsCollector, config_for("reverse_dns"), dns_resolver=resolver)
    ptr, domain = c.validate_output(target, await c.collect(target))
    assert ptr.type is FindingType.REVERSE_DNS
    assert ptr.normalized_value == "host-1.example.com"
    assert ptr.provenance_kind is ProvenanceKind.OBSERVED
    assert ptr.relation_hint is not None
    assert ptr.relation_hint.relation is RelationType.HAS_PTR
    assert ptr.relation_hint.subject_value == "192.0.2.1"
    assert domain.type is FindingType.DOMAIN
    assert domain.value == "example.com"
    assert domain.provenance_kind is ProvenanceKind.DERIVED
    assert domain.derived_from == [ptr.id]


async def test_reverse_dns_not_found_and_timeout(
    config_for: Config, make_target: MakeTarget
) -> None:
    target = make_target(TargetType.IP_ADDRESS, "2001:db8::1")
    c = build(ReverseDnsCollector, config_for("reverse_dns"), dns_resolver=FakeResolver())
    assert await c.collect(target) == []
    pointer = ipaddress.ip_address("2001:db8::1").reverse_pointer
    boom = FakeResolver({(pointer, "PTR"): TransientCollectorError("x")})
    with pytest.raises(TransientCollectorError):
        await build(ReverseDnsCollector, config_for("reverse_dns"), dns_resolver=boom).collect(
            target
        )


# ---------------------------------------------------------------------------------- rdap_ip
BOOTSTRAP_V4 = "https://data.iana.org/rdap/ipv4.json"
IP_URL = "https://rdap.example.org/ip/ip/192.0.2.1"  # most specific prefix wins (/24)


def rdap_collector(config_for: Config, client: httpx.AsyncClient) -> RdapIpCollector:
    return build(RdapIpCollector, config_for("rdap_ip"), http_client=client)


@respx.mock
async def test_rdap_ip(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    target = make_target(TargetType.IP_ADDRESS, "192.0.2.1")
    boot = respx.get(BOOTSTRAP_V4).mock(
        return_value=httpx.Response(200, json=load("rdap_bootstrap_ipv4.json"))
    )
    respx.get(IP_URL).mock(return_value=httpx.Response(200, json=load("rdap_ip_192_0_2_1.json")))
    c = rdap_collector(config_for, http_client)
    findings = c.validate_output(target, await c.collect(target))
    await c.collect(target)
    assert boot.call_count == 1  # bootstrap cached

    by_type = {f.type: f for f in findings}
    net = by_type[FindingType.NETWORK_REGISTRATION]
    assert net.value == "192.0.2.0/24"
    assert net.metadata["name"] == "EXAMPLE-NET"
    assert net.metadata["country"] == "ES"
    geo = by_type[FindingType.GEOLOCATION]
    assert geo.value == "ES"
    assert geo.metadata["basis"] == "registration"
    orgs = [f for f in findings if f.type is FindingType.ORGANIZATION]
    assert [o.value for o in orgs] == [
        "Example Hosting Ltd"
    ]  # individual and abuse contact skipped
    assert orgs[0].relation_hint is not None
    assert orgs[0].relation_hint.relation is RelationType.REGISTERED_BY
    assert all(f.evidence is not None for f in findings)


@respx.mock
async def test_rdap_ip_not_found_no_service_and_errors(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    respx.get(BOOTSTRAP_V4).mock(
        return_value=httpx.Response(200, json=load("rdap_bootstrap_ipv4.json"))
    )
    c = rdap_collector(config_for, http_client)
    # not covered by any bootstrap entry
    assert await c.collect(make_target(TargetType.IP_ADDRESS, "198.51.100.1")) == []
    target = make_target(TargetType.IP_ADDRESS, "192.0.2.1")
    for response, error in [
        (httpx.Response(404), None),
        (httpx.Response(429, headers={"Retry-After": "3"}), RateLimitedError),
        (httpx.Response(500), TransientCollectorError),
        (httpx.Response(200, text="oops"), PermanentCollectorError),
        (httpx.Response(200, json={"startAddress": None}), PermanentCollectorError),
    ]:
        respx.get(IP_URL).mock(return_value=response)
        if error is None:
            assert await c.collect(target) == []
        else:
            with pytest.raises(error):
                await c.collect(target)


# -------------------------------------------------------------------------------- cymru_asn
def test_origin_query_forms() -> None:
    assert origin_query(ipaddress.ip_address("192.0.2.1")) == "1.2.0.192.origin.asn.cymru.com"
    v6 = origin_query(ipaddress.ip_address("2001:db8::1"))
    assert v6.startswith("1.0.0.0.")
    assert v6.endswith(".8.b.d.0.1.0.0.2.origin6.asn.cymru.com")


async def test_cymru_asn(config_for: Config, make_target: MakeTarget) -> None:
    target = make_target(TargetType.IP_ADDRESS, "192.0.2.1")
    resolver = FakeResolver(
        {
            ("1.2.0.192.origin.asn.cymru.com", "TXT"): [
                "64500 | 192.0.2.0/24 | ES | ripencc | 2011-08-11"
            ],
            ("AS64500.asn.cymru.com", "TXT"): [
                "64500 | ES | ripencc | 2010-07-14 | EXAMPLE-AS, ES"
            ],
        }
    )
    c = build(CymruAsnCollector, config_for("cymru_asn"), dns_resolver=resolver)
    (asn,) = c.validate_output(target, await c.collect(target))
    assert asn.type is FindingType.AUTONOMOUS_SYSTEM
    assert asn.value == "AS64500"
    assert asn.metadata["prefix"] == "192.0.2.0/24"
    assert asn.metadata["name"] == "EXAMPLE-AS, ES"
    assert asn.relation_hint is not None
    assert asn.relation_hint.relation is RelationType.ANNOUNCED_BY
    assert asn.source == "team_cymru"


async def test_cymru_not_found_and_unexpected(config_for: Config, make_target: MakeTarget) -> None:
    target = make_target(TargetType.IP_ADDRESS, "192.0.2.1")
    assert (
        await build(
            CymruAsnCollector, config_for("cymru_asn"), dns_resolver=FakeResolver()
        ).collect(target)
        == []
    )
    junk = FakeResolver({("1.2.0.192.origin.asn.cymru.com", "TXT"): ["garbage"]})
    with pytest.raises(PermanentCollectorError):
        await build(CymruAsnCollector, config_for("cymru_asn"), dns_resolver=junk).collect(target)


# ---------------------------------------------------------------------------- geoip_maxmind
async def test_geoip_with_mock_reader(config_for: Config, make_target: MakeTarget) -> None:
    config = config_for("geoip_maxmind")
    c = GeoIpMaxmindCollector(
        config, CollectorDependencies(clock=lambda: FIXED_NOW), MockGeoIpReader()
    )
    target = make_target(TargetType.IP_ADDRESS, "192.0.2.10")
    (geo,) = c.validate_output(target, await c.collect(target))
    assert geo.value == "ES, Madrid"
    assert geo.metadata["accuracy_radius_km"] == 50
    assert geo.metadata["approximate"] is True
    assert await c.collect(make_target(TargetType.IP_ADDRESS, "192.0.2.99")) == []


def test_geoip_disabled_by_default(app_config: Any) -> None:
    assert app_config.collectors.resolve("geoip_maxmind").enabled is False


async def test_maxmind_reader_missing_database(tmp_path: Path) -> None:
    reader = MaxMindReader(tmp_path / "missing.mmdb")
    with pytest.raises(PermanentCollectorError):
        reader.lookup("192.0.2.1")
