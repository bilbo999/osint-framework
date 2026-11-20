"""Email basics: syntax, domain and MX records (offline parsing + DNS)."""

from __future__ import annotations

from typing import ClassVar

from email_validator import EmailNotValidError, validate_email
from pydantic import JsonValue

from app.analyzers.normalizers import normalize_domain, normalize_email, registrable_domain
from app.collectors.base import Collector
from app.collectors.builtin._support import dumps, resolver_of
from app.collectors.builtin.sources import DNS, LOCAL_PARSER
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


class EmailBasicsCollector(Collector):
    name: ClassVar[str] = "email_basics"
    description: ClassVar[str] = "Email syntax validation, domain and MX records."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.EMAIL})
    source: ClassVar[Source] = LOCAL_PARSER
    additional_sources: ClassVar[tuple[Source, ...]] = (DNS,)
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=20, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset(
        {FindingType.EMAIL_VALIDATION, FindingType.DOMAIN, FindingType.MX_RECORD}
    )

    async def collect(self, target: Target) -> list[Finding]:
        raw = target.value
        try:
            norm = normalize_email(raw)
            validate_email(norm.value, check_deliverability=False)
        except (ValueError, EmailNotValidError):
            return [self._validation(target, raw, raw, valid=False, domain=None)]

        local, _, domain = norm.value.rpartition("@")
        validation = self._validation(target, raw, norm.value, valid=True, domain=domain)
        findings = [validation]

        registrable = registrable_domain(domain) or domain
        findings.append(
            self.new_finding(
                target,
                type=FindingType.DOMAIN,
                value=domain,
                raw_value=domain,
                evidence=None,
                provenance_kind=ProvenanceKind.DERIVED,
                derived_from=[validation],
                relation_hint=RelationHint(
                    subject_type=EntityType.EMAIL,
                    subject_value=norm.value,
                    relation=RelationType.ASSOCIATED_WITH,
                ),
                metadata={"registrable_domain": registrable, "local_part_length": len(local)},
            )
        )

        answer = await resolver_of(self.deps).resolve(domain, "MX")
        if answer.records:
            evidence = self.new_evidence(
                target,
                kind=EvidenceKind.DNS_RESPONSE,
                content=dumps(answer.model_dump(mode="json")),
                request_summary=f"DNS MX {domain}",
                source=DNS,
            )
            seen: set[str] = set()
            for record in answer.records:
                preference, _, host = record.partition(" ")
                try:
                    host_norm = normalize_domain(host)
                except ValueError:
                    continue
                if not host or host_norm.value in seen:
                    continue
                seen.add(host_norm.value)
                findings.append(
                    self.new_finding(
                        target,
                        type=FindingType.MX_RECORD,
                        value=host,
                        raw_value={"record": record, "ttl": answer.ttl},
                        evidence=evidence,
                        normalized_value=host_norm.value,
                        normalization_steps=host_norm.steps,
                        relation_hint=RelationHint(
                            subject_type=EntityType.DOMAIN,
                            subject_value=domain,
                            relation=RelationType.MAIL_HANDLED_BY,
                        ),
                        metadata={"preference": int(preference) if preference.isdigit() else None},
                        source=DNS,
                    )
                )
        return findings

    def _validation(
        self, target: Target, raw: str, normalized: str, *, valid: bool, domain: str | None
    ) -> Finding:
        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.COMPUTED,
            content=dumps({"input": raw, "normalized": normalized, "syntax_valid": valid}),
            request_summary="local email syntax validation",
        )
        meta: dict[str, JsonValue] = {"syntax_valid": valid, "domain": domain}
        return self.new_finding(
            target,
            type=FindingType.EMAIL_VALIDATION,
            value="valid" if valid else "invalid",
            raw_value=raw,
            evidence=evidence,
            provenance_kind=ProvenanceKind.DERIVED,
            metadata={**meta, "normalized_email": normalized},
        )
