"""DNS records of a domain: A, AAAA, CNAME, MX, NS and TXT (SPECS.md §5)."""

from __future__ import annotations

import asyncio
from typing import ClassVar

from pydantic import JsonValue

from app.analyzers.normalizers import NormalizedValue, normalize_domain, normalize_ip
from app.collectors.base import Collector
from app.collectors.builtin._support import dumps, resolver_of, target_domain
from app.collectors.builtin.sources import DNS
from app.collectors.dns import DnsAnswer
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
from app.domain.finding import FindingText

DEFAULT_RECORD_TYPES = ("A", "AAAA", "CNAME", "MX", "NS", "TXT")
_MAX_TXT_CHARS = 4096


class DnsRecordsCollector(Collector):
    name: ClassVar[str] = "dns_records"
    description: ClassVar[str] = "DNS records (A, AAAA, CNAME, MX, NS, TXT) of a domain."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.DOMAIN})
    source: ClassVar[Source] = DNS
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=20, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset(
        {
            FindingType.IP_ADDRESS,
            FindingType.DOMAIN,
            FindingType.SUBDOMAIN,
            FindingType.MX_RECORD,
            FindingType.NS_RECORD,
            FindingType.TXT_RECORD,
        }
    )

    def _record_types(self) -> list[str]:
        raw = self.config.options.get("record_types")
        if isinstance(raw, list):
            chosen = [t.upper() for t in raw if isinstance(t, str)]
            return [t for t in chosen if t in DEFAULT_RECORD_TYPES] or list(DEFAULT_RECORD_TYPES)
        return list(DEFAULT_RECORD_TYPES)

    async def collect(self, target: Target) -> list[Finding]:
        domain = target_domain(target)
        resolver = resolver_of(self.deps)
        answers = await asyncio.gather(*(resolver.resolve(domain, t) for t in self._record_types()))
        findings: list[Finding] = []
        for answer in answers:
            if answer.records:
                findings.extend(self._findings_for(target, domain, answer))
        return findings

    # ------------------------------------------------------------------ per record type
    def _findings_for(self, target: Target, domain: str, answer: DnsAnswer) -> list[Finding]:
        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.DNS_RESPONSE,
            content=dumps(answer.model_dump(mode="json")),
            request_summary=f"DNS {answer.rdtype} {answer.name}",
        )
        findings: list[Finding] = []
        seen: set[tuple[FindingType, str]] = set()
        for record in answer.records:
            built = self._one(target, domain, answer, record)
            if built is None:
                continue
            ftype, value, norm, hint, meta = built
            if (ftype, norm.value) in seen:
                continue
            seen.add((ftype, norm.value))
            findings.append(
                self.new_finding(
                    target,
                    type=ftype,
                    value=value,
                    raw_value={"rdtype": answer.rdtype, "record": record, "ttl": answer.ttl},
                    evidence=evidence,
                    normalized_value=norm.value,
                    normalization_steps=norm.steps,
                    relation_hint=hint,
                    metadata={"record_type": answer.rdtype, "ttl": answer.ttl, **meta},
                )
            )
        return findings

    def _one(
        self, target: Target, domain: str, answer: DnsAnswer, record: str
    ) -> (
        tuple[FindingType, FindingText, NormalizedValue, RelationHint | None, dict[str, JsonValue]]
        | None
    ):
        rdtype = answer.rdtype.upper()

        def subject() -> RelationHint:
            return RelationHint(
                subject_type=EntityType.DOMAIN,
                subject_value=domain,
                relation=RelationType.RESOLVES_TO,
            )

        try:
            if rdtype in {"A", "AAAA"}:
                return (FindingType.IP_ADDRESS, record, normalize_ip(record), subject(), {})
            if rdtype == "CNAME":
                norm = normalize_domain(record)
                ftype = (
                    FindingType.SUBDOMAIN
                    if norm.value.endswith(f".{domain}")
                    else FindingType.DOMAIN
                )
                return (ftype, record, norm, subject(), {})
            if rdtype == "MX":
                preference, _, host = record.partition(" ")
                if not host:
                    return None
                hint = RelationHint(
                    subject_type=EntityType.DOMAIN,
                    subject_value=domain,
                    relation=RelationType.MAIL_HANDLED_BY,
                )
                meta: dict[str, JsonValue] = {
                    "preference": int(preference) if preference.isdigit() else None
                }
                return (FindingType.MX_RECORD, host, normalize_domain(host), hint, meta)
            if rdtype == "NS":
                hint = RelationHint(
                    subject_type=EntityType.DOMAIN,
                    subject_value=domain,
                    relation=RelationType.NAME_SERVED_BY,
                )
                return (FindingType.NS_RECORD, record, normalize_domain(record), hint, {})
        except ValueError:
            return None  # malformed record data: skip it, keep the rest of the answer
        if rdtype == "TXT" and record.strip():
            text = record[:_MAX_TXT_CHARS]
            meta = {"truncated": True} if len(record) > _MAX_TXT_CHARS else {}
            return (FindingType.TXT_RECORD, text, NormalizedValue(text), None, meta)
        return None
