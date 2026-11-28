"""Decompose a URL into URL, domain, subdomain, TLD and resolved IPs (offline parsing + DNS)."""

from __future__ import annotations

import ipaddress
from typing import ClassVar
from urllib.parse import urlsplit

from app.analyzers.normalizers import (
    normalize_domain,
    normalize_ip,
    normalize_url,
    public_suffix,
    registrable_domain,
)
from app.collectors.base import Collector
from app.collectors.builtin._support import dumps, resolver_of
from app.collectors.builtin.sources import DNS, LOCAL_PARSER
from app.collectors.errors import TargetInputError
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
from app.domain.finding import USER_SEED_ORIGIN


class UrlAnalysisCollector(Collector):
    name: ClassVar[str] = "url_analysis"
    description: ClassVar[str] = (
        "URL structure (domain, subdomain, TLD) and the IPs its host resolves to."
    )
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.URL})
    source: ClassVar[Source] = LOCAL_PARSER
    additional_sources: ClassVar[tuple[Source, ...]] = (DNS,)
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=10, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset(
        {
            FindingType.URL,
            FindingType.DOMAIN,
            FindingType.SUBDOMAIN,
            FindingType.TLD,
            FindingType.IP_ADDRESS,
        }
    )
    # No `echo_types` (ADR-029 (3), deviation): the IP of a literal-IP URL is an echo, but for a
    # host name the IPs come from resolving it, which is a discovery; so ip_address counts.

    async def collect(self, target: Target) -> list[Finding]:
        raw = target.value
        try:
            url_norm = normalize_url(raw)
        except ValueError as exc:
            raise TargetInputError("not a valid http(s) URL") from exc
        host = urlsplit(url_norm.value).hostname or ""

        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.COMPUTED,
            content=dumps({"input": raw, "normalized": url_norm.value, "host": host}),
            request_summary="local URL parsing",
        )
        url_finding = self.new_finding(
            target,
            type=FindingType.URL,
            value=raw,
            raw_value=raw,
            evidence=evidence,
            normalized_value=url_norm.value,
            normalization_steps=url_norm.steps,
            provenance_kind=ProvenanceKind.DERIVED,
        )
        findings = [url_finding]

        if _is_ip(host):
            ip = normalize_ip(host)
            findings.append(
                self.new_finding(
                    target,
                    type=FindingType.IP_ADDRESS,
                    value=host,
                    raw_value=host,
                    evidence=None,
                    normalized_value=ip.value,
                    normalization_steps=ip.steps,
                    provenance_kind=ProvenanceKind.DERIVED,
                    derived_from=[url_finding],
                    relation_hint=_hint(url_norm.value, EntityType.URL, RelationType.HOSTED_ON),
                    metadata={"origin": USER_SEED_ORIGIN, "seed_field": "url_host"},
                )
            )
            return findings

        host_norm = normalize_domain(host)
        registrable = registrable_domain(host_norm.value)
        suffix = public_suffix(host_norm.value)
        if registrable:
            findings.append(self._derived(target, FindingType.DOMAIN, registrable, url_finding))
        if registrable and host_norm.value != registrable:
            findings.append(
                self._derived(
                    target,
                    FindingType.SUBDOMAIN,
                    host_norm.value,
                    url_finding,
                    hint=_hint(registrable, EntityType.DOMAIN, RelationType.HAS_SUBDOMAIN),
                )
            )
        if suffix:
            findings.append(self._derived(target, FindingType.TLD, suffix, url_finding))
        findings.extend(await self._resolve(target, host_norm.value))
        return findings

    def _derived(
        self,
        target: Target,
        ftype: FindingType,
        value: str,
        parent: Finding,
        hint: RelationHint | None = None,
    ) -> Finding:
        return self.new_finding(
            target,
            type=ftype,
            value=value,
            raw_value=value,
            evidence=None,
            provenance_kind=ProvenanceKind.DERIVED,
            derived_from=[parent],
            relation_hint=hint,
        )

    async def _resolve(self, target: Target, host: str) -> list[Finding]:
        resolver = resolver_of(self.deps)
        findings: list[Finding] = []
        seen: set[str] = set()
        for rdtype in ("A", "AAAA"):
            answer = await resolver.resolve(host, rdtype)
            if not answer.records:
                continue
            evidence = self.new_evidence(
                target,
                kind=EvidenceKind.DNS_RESPONSE,
                content=dumps(answer.model_dump(mode="json")),
                request_summary=f"DNS {rdtype} {host}",
                source=DNS,
            )
            for record in answer.records:
                try:
                    ip = normalize_ip(record)
                except ValueError:
                    continue
                if ip.value in seen:
                    continue
                seen.add(ip.value)
                findings.append(
                    self.new_finding(
                        target,
                        type=FindingType.IP_ADDRESS,
                        value=record,
                        raw_value={"rdtype": rdtype, "record": record, "ttl": answer.ttl},
                        evidence=evidence,
                        normalized_value=ip.value,
                        normalization_steps=ip.steps,
                        relation_hint=_hint(host, EntityType.DOMAIN, RelationType.RESOLVES_TO),
                        metadata={"record_type": rdtype, "host": host},
                        source=DNS,
                    )
                )
        return findings


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _hint(subject: str, subject_type: EntityType, relation: RelationType) -> RelationHint:
    return RelationHint(subject_type=subject_type, subject_value=subject, relation=relation)
