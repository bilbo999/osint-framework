from __future__ import annotations

from collections.abc import Callable

import pytest

from app.collectors.builtin.dns_records import DnsRecordsCollector
from app.collectors.errors import CollectorTimeoutError, TransientCollectorError
from app.core.config import CollectorConfig
from app.domain import EntityType, FindingType, ProvenanceKind, RelationType, Target
from tests.fixtures.fake_dns import FakeResolver
from tests.unit.collectors.builtin.conftest import build

ZONE: dict[tuple[str, str], list[str] | Exception] = {
    ("example.com", "A"): ["192.0.2.1", "192.0.2.1"],
    ("example.com", "AAAA"): ["2001:DB8:0:0:0:0:0:1"],
    ("example.com", "CNAME"): ["edge.example.com."],
    ("example.com", "MX"): ["10 mail.example.com.", "bad"],
    ("example.com", "NS"): ["NS1.example.net."],
    ("example.com", "TXT"): ["v=spf1 -all", "  "],
}


async def test_emits_traceable_findings(
    config_for: Callable[[str], CollectorConfig], domain_target: Target
) -> None:
    collector = build(
        DnsRecordsCollector, config_for("dns_records"), dns_resolver=FakeResolver(ZONE)
    )
    findings = collector.validate_output(domain_target, await collector.collect(domain_target))
    by_type = {t: [f for f in findings if f.type is t] for t in FindingType}

    ips = by_type[FindingType.IP_ADDRESS]
    assert [f.normalized_value for f in ips] == ["192.0.2.1", "2001:db8::1"]  # deduplicated
    assert ips[0].relation_hint is not None
    assert ips[0].relation_hint.relation is RelationType.RESOLVES_TO
    assert ips[0].relation_hint.subject_type is EntityType.DOMAIN
    assert ips[0].relation_hint.subject_value == "example.com"
    assert ips[1].normalization_steps[0].operation == "compress_ipv6"

    (cname,) = by_type[FindingType.SUBDOMAIN]
    assert cname.normalized_value == "edge.example.com"

    (mx,) = by_type[FindingType.MX_RECORD]  # the malformed one is skipped
    assert mx.normalized_value == "mail.example.com"
    assert mx.metadata["preference"] == 10
    assert mx.relation_hint is not None
    assert mx.relation_hint.relation is RelationType.MAIL_HANDLED_BY

    (ns,) = by_type[FindingType.NS_RECORD]
    assert ns.normalized_value == "ns1.example.net"
    assert ns.relation_hint is not None
    assert ns.relation_hint.relation is RelationType.NAME_SERVED_BY

    (txt,) = by_type[FindingType.TXT_RECORD]  # blank TXT ignored
    assert txt.value == "v=spf1 -all"

    for finding in findings:
        assert finding.provenance_kind is ProvenanceKind.OBSERVED
        assert finding.evidence is not None
        assert finding.evidence.request_summary
        assert finding.source == "dns"


async def test_nxdomain_is_success_with_no_findings(
    config_for: Callable[[str], CollectorConfig], domain_target: Target
) -> None:
    collector = build(DnsRecordsCollector, config_for("dns_records"), dns_resolver=FakeResolver())
    assert await collector.collect(domain_target) == []


async def test_timeout_is_transient(
    config_for: Callable[[str], CollectorConfig], domain_target: Target
) -> None:
    resolver = FakeResolver({("example.com", "A"): CollectorTimeoutError("DNS timeout")})
    collector = build(DnsRecordsCollector, config_for("dns_records"), dns_resolver=resolver)
    with pytest.raises(TransientCollectorError):
        await collector.collect(domain_target)


async def test_record_types_option(
    config_for: Callable[[str], CollectorConfig], domain_target: Target
) -> None:
    config = config_for("dns_records").model_copy(update={"options": {"record_types": ["a", "ns"]}})
    resolver = FakeResolver(ZONE)
    await build(DnsRecordsCollector, config, dns_resolver=resolver).collect(domain_target)
    assert sorted(t for _, t in resolver.queries) == ["A", "NS"]


async def test_cname_outside_domain_is_a_domain(
    config_for: Callable[[str], CollectorConfig], domain_target: Target
) -> None:
    resolver = FakeResolver({("example.com", "CNAME"): ["target.example.net."]})
    collector = build(DnsRecordsCollector, config_for("dns_records"), dns_resolver=resolver)
    (finding,) = await collector.collect(domain_target)
    assert finding.type is FindingType.DOMAIN
