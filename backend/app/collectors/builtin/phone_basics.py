"""Offline phone number analysis (libphonenumber data only; no external lookups)."""

from __future__ import annotations

from typing import ClassVar

import phonenumbers
from pydantic import JsonValue

from app.analyzers.normalizers import normalize_phone
from app.collectors.base import Collector
from app.collectors.builtin._support import dumps, option_str
from app.collectors.builtin.sources import LOCAL_PARSER
from app.domain import (
    EvidenceKind,
    Finding,
    FindingType,
    ProvenanceKind,
    RateLimit,
    Source,
    Target,
    TargetType,
)
from app.domain.finding import USER_SEED_ORIGIN

_TYPE_NAMES = {
    value: name.lower()
    for name, value in vars(phonenumbers.PhoneNumberType).items()
    if name.isupper() and isinstance(value, int)
}


class PhoneBasicsCollector(Collector):
    name: ClassVar[str] = "phone_basics"
    description: ClassVar[str] = (
        "E.164 form, country/region and line type of a phone number (offline)."
    )
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.PHONE})
    source: ClassVar[Source] = LOCAL_PARSER
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=100, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset(
        {FindingType.PHONE, FindingType.PHONE_METADATA}
    )
    #: The phone is the target itself in E.164 form; only its metadata is new (ADR-029 (3)).
    echo_types: ClassVar[frozenset[FindingType]] = frozenset({FindingType.PHONE})

    async def collect(self, target: Target) -> list[Finding]:
        raw = target.value
        region_hint = option_str(self.config.options, "default_region", "") or None
        try:
            norm = normalize_phone(raw, region_hint, require_valid=False)
        except ValueError:
            return [self._metadata(target, raw, None, {"valid": False, "possible": False})]

        number = phonenumbers.parse(norm.value)
        valid = phonenumbers.is_valid_number(number)
        region = phonenumbers.region_code_for_number(
            number
        ) or phonenumbers.region_code_for_country_code(number.country_code or 0)
        meta: dict[str, JsonValue] = {
            "valid": valid,
            "possible": True,
            "country_code": number.country_code,
            "region": region,
            "number_type": _TYPE_NAMES.get(phonenumbers.number_type(number)) if valid else None,
        }
        phone_evidence = self.new_evidence(
            target,
            kind=EvidenceKind.COMPUTED,
            content=dumps({"input": raw, "e164": norm.value, **meta}),
            request_summary="local phone number parsing",
        )
        phone = self.new_finding(
            target,
            type=FindingType.PHONE,
            value=raw,
            raw_value=raw,
            evidence=phone_evidence,
            normalized_value=norm.value,
            normalization_steps=norm.steps,
            provenance_kind=ProvenanceKind.DERIVED,
            metadata={"e164": norm.value, "region": region, "origin": USER_SEED_ORIGIN},
        )
        return [phone, self._metadata(target, raw, norm.value, meta, parent=phone)]

    def _metadata(
        self,
        target: Target,
        raw: str,
        e164: str | None,
        meta: dict[str, JsonValue],
        parent: Finding | None = None,
    ) -> Finding:
        evidence = None
        if parent is None:
            evidence = self.new_evidence(
                target,
                kind=EvidenceKind.COMPUTED,
                content=dumps({"input": raw, **meta}),
                request_summary="local phone number parsing",
            )
        return self.new_finding(
            target,
            type=FindingType.PHONE_METADATA,
            value=e164 or "invalid",
            raw_value=raw,
            evidence=evidence,
            provenance_kind=ProvenanceKind.DERIVED,
            derived_from=[parent] if parent else None,
            metadata=meta,
        )
