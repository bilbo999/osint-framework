"""SPF and DMARC policies of a domain, parsed deterministically from their TXT records.

Findings are DERIVED (ADR-012): the policy is a parse of the TXT record, and the same DNS
evidence (the TXT response) backs it. Absence is reported too (`present=false`).
"""

from __future__ import annotations

from typing import ClassVar

from pydantic import JsonValue

from app.collectors.base import Collector
from app.collectors.builtin._support import dumps, resolver_of, target_domain
from app.collectors.builtin.sources import DNS
from app.collectors.dns import DnsAnswer
from app.domain import (
    Evidence,
    EvidenceKind,
    Finding,
    FindingType,
    ProvenanceKind,
    RateLimit,
    Source,
    Target,
    TargetType,
)

_SPF_QUALIFIERS = "+-~?"


def parse_spf(record: str) -> dict[str, JsonValue]:
    """`v=spf1 include:_spf.example.net -all` -> mechanisms, includes, all, redirect."""
    mechanisms: list[JsonValue] = []
    includes: list[JsonValue] = []
    all_term: str | None = None
    redirect: str | None = None
    for term in record.split()[1:]:
        lowered = term.lower()
        if lowered.startswith("redirect="):
            redirect = term.split("=", 1)[1]
            continue
        if "=" in term and ":" not in term.split("=", 1)[0]:
            continue  # unknown modifier (exp=, ...)
        mechanisms.append(term)
        bare = lowered.lstrip(_SPF_QUALIFIERS)
        if bare == "all":
            all_term = term if term[0] in _SPF_QUALIFIERS else f"+{term}"
        elif bare.startswith("include:"):
            includes.append(term.split(":", 1)[1])
    return {
        "mechanisms": mechanisms,
        "includes": includes,
        "all": all_term,
        "redirect": redirect,
    }


def parse_dmarc(record: str) -> dict[str, JsonValue]:
    """`v=DMARC1; p=reject; rua=mailto:...` -> policy and reporting tags."""
    tags: dict[str, str] = {}
    for part in record.split(";"):
        key, sep, value = part.strip().partition("=")
        if sep:
            tags.setdefault(key.strip().lower(), value.strip())

    def split_uris(raw: str | None) -> list[JsonValue]:
        return [u.strip() for u in raw.split(",") if u.strip()] if raw else []

    pct = tags.get("pct", "")
    return {
        "policy": tags.get("p", "").lower() or "none",
        "subdomain_policy": tags.get("sp", "").lower() or None,
        "pct": int(pct) if pct.isdigit() else None,
        "rua": split_uris(tags.get("rua")),
        "ruf": split_uris(tags.get("ruf")),
        "adkim": tags.get("adkim"),
        "aspf": tags.get("aspf"),
    }


class MailSecurityCollector(Collector):
    name: ClassVar[str] = "mail_security"
    description: ClassVar[str] = "SPF and DMARC policies of a domain (parsed from DNS TXT)."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.DOMAIN})
    source: ClassVar[Source] = DNS
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=20, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset(
        {FindingType.SPF_POLICY, FindingType.DMARC_POLICY}
    )

    async def collect(self, target: Target) -> list[Finding]:
        domain = target_domain(target)
        resolver = resolver_of(self.deps)
        apex = await resolver.resolve(domain, "TXT")
        dmarc = await resolver.resolve(f"_dmarc.{domain}", "TXT")
        return [self._spf(target, apex), self._dmarc(target, dmarc)]

    def _evidence(self, target: Target, answer: DnsAnswer) -> Evidence:
        return self.new_evidence(
            target,
            kind=EvidenceKind.DNS_RESPONSE,
            content=dumps(answer.model_dump(mode="json")),
            request_summary=f"DNS TXT {answer.name}",
        )

    def _spf(self, target: Target, answer: DnsAnswer) -> Finding:
        records = [r for r in answer.records if r.strip().lower().startswith("v=spf1")]
        evidence = self._evidence(target, answer)
        if not records:
            return self._finding(
                target, FindingType.SPF_POLICY, "absent", None, evidence, {"present": False}
            )
        meta = parse_spf(records[0])
        meta.update({"present": True, "multiple_records": len(records) > 1})
        return self._finding(target, FindingType.SPF_POLICY, records[0], records, evidence, meta)

    def _dmarc(self, target: Target, answer: DnsAnswer) -> Finding:
        records = [r for r in answer.records if r.strip().lower().startswith("v=dmarc1")]
        evidence = self._evidence(target, answer)
        if not records:
            return self._finding(
                target,
                FindingType.DMARC_POLICY,
                "absent",
                None,
                evidence,
                {"present": False, "policy": "absent"},
            )
        meta = parse_dmarc(records[0])
        meta.update({"present": True, "multiple_records": len(records) > 1})
        return self._finding(target, FindingType.DMARC_POLICY, records[0], records, evidence, meta)

    def _finding(
        self,
        target: Target,
        ftype: FindingType,
        value: str,
        raw: list[str] | None,
        evidence: Evidence,
        meta: dict[str, JsonValue],
    ) -> Finding:
        return self.new_finding(
            target,
            type=ftype,
            value=value,
            raw_value=list(raw) if raw is not None else None,
            evidence=evidence,
            provenance_kind=ProvenanceKind.DERIVED,
            metadata=meta,
        )
