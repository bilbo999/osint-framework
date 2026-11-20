"""Reverse DNS (PTR) of an IP address."""

from __future__ import annotations

import ipaddress
from typing import ClassVar

from app.analyzers.normalizers import normalize_domain, normalize_ip, registrable_domain
from app.collectors.base import Collector
from app.collectors.builtin._support import dumps, resolver_of
from app.collectors.builtin.sources import DNS
from app.domain import (
    EntityType,
    EvidenceKind,
    Finding,
    FindingType,
    ProvenanceKind,
    RateLimit,
    RelationHint,
    RelationType,
    Source,
    Target,
    TargetType,
)


class ReverseDnsCollector(Collector):
    name: ClassVar[str] = "reverse_dns"
    description: ClassVar[str] = "PTR (reverse DNS) hostnames of an IP address."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.IP_ADDRESS})
    source: ClassVar[Source] = DNS
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=20, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset(
        {FindingType.REVERSE_DNS, FindingType.DOMAIN}
    )

    async def collect(self, target: Target) -> list[Finding]:
        ip = normalize_ip(target.value).value
        pointer = ipaddress.ip_address(ip).reverse_pointer
        answer = await resolver_of(self.deps).resolve(pointer, "PTR")
        if not answer.records:
            return []
        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.DNS_RESPONSE,
            content=dumps(answer.model_dump(mode="json")),
            request_summary=f"DNS PTR {pointer}",
        )
        findings: list[Finding] = []
        seen: set[str] = set()
        for record in answer.records:
            try:
                norm = normalize_domain(record)
            except ValueError:
                continue
            if norm.value in seen:
                continue
            seen.add(norm.value)
            ptr = self.new_finding(
                target,
                type=FindingType.REVERSE_DNS,
                value=record,
                raw_value={"ptr": record, "ttl": answer.ttl},
                evidence=evidence,
                normalized_value=norm.value,
                normalization_steps=norm.steps,
                relation_hint=RelationHint(
                    subject_type=EntityType.IP_ADDRESS,
                    subject_value=ip,
                    relation=RelationType.HAS_PTR,
                ),
                metadata={"ttl": answer.ttl},
            )
            findings.append(ptr)
            registrable = registrable_domain(norm.value)
            if registrable and registrable not in seen:
                seen.add(registrable)
                findings.append(
                    self.new_finding(
                        target,
                        type=FindingType.DOMAIN,
                        value=registrable,
                        raw_value=norm.value,
                        evidence=None,
                        provenance_kind=ProvenanceKind.DERIVED,
                        derived_from=[ptr],
                        metadata={"derived_from_ptr": norm.value},
                    )
                )
        return findings
