from __future__ import annotations

from collections.abc import Callable

from app.collectors.builtin.mail_security import MailSecurityCollector, parse_dmarc, parse_spf
from app.core.config import CollectorConfig
from app.domain import FindingType, ProvenanceKind, Target
from tests.fixtures.fake_dns import FakeResolver
from tests.unit.collectors.builtin.conftest import build


def test_parse_spf() -> None:
    meta = parse_spf("v=spf1 ip4:192.0.2.0/24 include:_spf.example.net -all")
    assert meta["mechanisms"] == ["ip4:192.0.2.0/24", "include:_spf.example.net", "-all"]
    assert meta["includes"] == ["_spf.example.net"]
    assert meta["all"] == "-all"
    assert parse_spf("v=spf1 redirect=_spf.example.net")["redirect"] == "_spf.example.net"
    assert parse_spf("v=spf1 mx")["all"] is None


def test_parse_dmarc() -> None:
    meta = parse_dmarc(
        "v=DMARC1; p=Reject; sp=none; pct=50; rua=mailto:a@example.com,mailto:b@example.com"
    )
    assert meta["policy"] == "reject"
    assert meta["subdomain_policy"] == "none"
    assert meta["pct"] == 50
    assert meta["rua"] == ["mailto:a@example.com", "mailto:b@example.com"]


async def test_spf_and_dmarc_are_derived_with_txt_evidence(
    config_for: Callable[[str], CollectorConfig], domain_target: Target
) -> None:
    resolver = FakeResolver(
        {
            ("example.com", "TXT"): [
                "google-site-verification=x",
                "v=spf1 include:_spf.example.net -all",
            ],
            ("_dmarc.example.com", "TXT"): ["v=DMARC1; p=quarantine"],
        }
    )
    collector = build(MailSecurityCollector, config_for("mail_security"), dns_resolver=resolver)
    spf, dmarc = collector.validate_output(domain_target, await collector.collect(domain_target))
    assert spf.type is FindingType.SPF_POLICY
    assert spf.provenance_kind is ProvenanceKind.DERIVED
    assert spf.metadata["all"] == "-all"
    assert spf.metadata["includes"] == ["_spf.example.net"]
    assert spf.evidence is not None
    assert "_spf.example.net" in spf.evidence.content
    assert dmarc.metadata["policy"] == "quarantine"
    assert dmarc.provenance_kind is ProvenanceKind.DERIVED


async def test_absent_policies_are_reported(
    config_for: Callable[[str], CollectorConfig], domain_target: Target
) -> None:
    collector = build(
        MailSecurityCollector, config_for("mail_security"), dns_resolver=FakeResolver()
    )
    spf, dmarc = collector.validate_output(domain_target, await collector.collect(domain_target))
    assert dmarc.metadata["policy"] == "absent"
    assert dmarc.metadata["present"] is False
    assert spf.metadata["present"] is False
