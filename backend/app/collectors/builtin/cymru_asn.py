"""IP -> ASN mapping through Team Cymru's public DNS service."""

from __future__ import annotations

import ipaddress
from typing import ClassVar

from pydantic import JsonValue

from app.analyzers.normalizers import normalize_ip
from app.collectors.base import Collector
from app.collectors.builtin._support import dumps, resolver_of
from app.collectors.builtin.sources import TEAM_CYMRU
from app.collectors.dns import DnsAnswer
from app.collectors.errors import PermanentCollectorError
from app.domain import (
    EntityType,
    EvidenceKind,
    Finding,
    FindingType,
    RateLimit,
    RelationHint,
    RelationType,
    Source,
    Target,
    TargetType,
)


def origin_query(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str:
    """`192.0.2.1` -> `1.2.0.192.origin.asn.cymru.com`; IPv6 uses reversed nibbles + origin6."""
    if address.version == 4:
        return f"{'.'.join(reversed(str(address).split('.')))}.origin.asn.cymru.com"
    nibbles = address.exploded.replace(":", "")
    return f"{'.'.join(reversed(nibbles))}.origin6.asn.cymru.com"


def _fields(record: str) -> list[str]:
    return [part.strip() for part in record.strip('"').split("|")]


class CymruAsnCollector(Collector):
    name: ClassVar[str] = "cymru_asn"
    description: ClassVar[str] = "Autonomous system announcing an IP (Team Cymru IP-to-ASN, DNS)."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.IP_ADDRESS})
    source: ClassVar[Source] = TEAM_CYMRU
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=5, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset({FindingType.AUTONOMOUS_SYSTEM})

    async def collect(self, target: Target) -> list[Finding]:
        ip = normalize_ip(target.value).value
        resolver = resolver_of(self.deps)
        origin = await resolver.resolve(origin_query(ipaddress.ip_address(ip)), "TXT")
        if not origin.records:
            return []
        # "13335 | 192.0.2.0/24 | AU | apnic | 2011-08-11" (several ASNs may be joined by spaces)
        origin_fields = _fields(origin.records[0])
        if len(origin_fields) < 5 or not origin_fields[0].split()[0].isdigit():
            raise PermanentCollectorError("unexpected Team Cymru origin response")
        asn = origin_fields[0].split()[0]
        details: DnsAnswer = await resolver.resolve(f"AS{asn}.asn.cymru.com", "TXT")
        # "13335 | US | arin | 2010-07-14 | EXAMPLE-AS, US"
        detail_fields = _fields(details.records[0]) if details.records else []
        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.DNS_RESPONSE,
            content=dumps([origin.model_dump(mode="json"), details.model_dump(mode="json")]),
            request_summary=f"DNS TXT {origin.name} + AS{asn}.asn.cymru.com",
        )
        meta: dict[str, JsonValue] = {
            "asn": int(asn),
            "prefix": origin_fields[1],
            "country": origin_fields[2] or None,
            "registry": origin_fields[3] or None,
            "allocated": origin_fields[4] or None,
            "name": detail_fields[4] if len(detail_fields) >= 5 else None,
        }
        return [
            self.new_finding(
                target,
                type=FindingType.AUTONOMOUS_SYSTEM,
                value=f"AS{asn}",
                raw_value={"origin": origin.records[0], "asn_record": [*detail_fields]},
                evidence=evidence,
                relation_hint=RelationHint(
                    subject_type=EntityType.IP_ADDRESS,
                    subject_value=ip,
                    relation=RelationType.ANNOUNCED_BY,
                ),
                metadata=meta,
            )
        ]
