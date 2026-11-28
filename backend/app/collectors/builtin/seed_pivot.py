"""Pivots from the seeds the user typed for a person/organization target.

Everything emitted here is DERIVED from what the USER supplied (`metadata.origin="user_seed"`):
it is not evidence about the subject, so the scoring engine must not count it as exposure
(Phase 7). The orchestrator's pivot rules turn these findings into child targets.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import ClassVar

from app.analyzers.normalizers import (
    NormalizedValue,
    normalize_domain,
    normalize_email,
    normalize_phone,
    normalize_username,
)
from app.collectors.base import Collector
from app.collectors.builtin._support import dumps, option_str
from app.collectors.builtin.sources import LOCAL_PARSER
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

ORIGIN = "user_seed"


class SeedPivotCollector(Collector):
    name: ClassVar[str] = "seed_pivot"
    description: ClassVar[str] = (
        "Turns user-provided seeds (names, usernames, emails...) into pivots."
    )
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset(
        {TargetType.PERSON, TargetType.ORGANIZATION}
    )
    source: ClassVar[Source] = LOCAL_PARSER
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=100, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset(
        {
            FindingType.PERSON_NAME,
            FindingType.USERNAME,
            FindingType.EMAIL,
            FindingType.PHONE,
            FindingType.DOMAIN,
        }
    )
    #: Everything it emits restates what the user typed (ADR-029 (3)).
    echo_types: ClassVar[frozenset[FindingType]] = data_types

    async def collect(self, target: Target) -> list[Finding]:
        seeds = target.seeds
        if seeds is None or seeds.is_empty():
            return []
        subject_type = (
            EntityType.PERSON if target.type is TargetType.PERSON else EntityType.ORGANIZATION
        )
        region = option_str(self.config.options, "default_region", "") or None
        phone: Callable[[str], NormalizedValue] = lambda raw: normalize_phone(  # noqa: E731
            raw, region, require_valid=False
        )

        findings: list[Finding] = []
        full_name = " ".join(p for p in (seeds.first_name, seeds.last_name) if p)
        if full_name and target.type is TargetType.PERSON:
            findings.append(
                self._seed(
                    target, "name", FindingType.PERSON_NAME, full_name, NormalizedValue(full_name)
                )
            )
        plan: list[
            tuple[str, FindingType, list[str], Callable[[str], NormalizedValue], RelationType]
        ]
        plan = [
            (
                "username",
                FindingType.USERNAME,
                seeds.usernames,
                normalize_username,
                RelationType.USES,
            ),
            ("email", FindingType.EMAIL, seeds.emails, normalize_email, RelationType.HAS_EMAIL),
            ("phone", FindingType.PHONE, seeds.phones, phone, RelationType.HAS_PHONE),
            (
                "domain",
                FindingType.DOMAIN,
                seeds.related_domains,
                normalize_domain,
                RelationType.OWNS,
            ),
        ]
        for field, ftype, values, normalizer, relation in plan:
            for raw in values:
                try:
                    norm = normalizer(raw)
                except ValueError:
                    continue
                findings.append(
                    self._seed(
                        target,
                        field,
                        ftype,
                        raw,
                        norm,
                        RelationHint(
                            subject_type=subject_type,
                            subject_value=target.value,
                            relation=relation,
                        ),
                    )
                )
        return findings

    def _seed(
        self,
        target: Target,
        field: str,
        ftype: FindingType,
        raw: str,
        norm: NormalizedValue,
        hint: RelationHint | None = None,
    ) -> Finding:
        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.COMPUTED,
            content=dumps({"origin": ORIGIN, "seed_field": field, "value": raw}),
            request_summary=f"user-provided seed ({field})",
        )
        return self.new_finding(
            target,
            type=ftype,
            value=raw,
            raw_value=raw,
            evidence=evidence,
            normalized_value=norm.value,
            normalization_steps=norm.steps,
            provenance_kind=ProvenanceKind.DERIVED,
            relation_hint=hint,
            metadata={"origin": ORIGIN, "seed_field": field},
        )
