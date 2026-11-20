"""Certificate Transparency via crt.sh: certificates and subdomains of a domain.

crt.sh is slow and often answers 5xx: the configured rate limit (1 per 5 s) and timeout must
be respected. Only the public JSON endpoint is queried.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, ClassVar

from pydantic import JsonValue

from app.analyzers.normalizers import NormalizedValue, normalize_domain
from app.collectors.base import Collector
from app.collectors.builtin._support import (
    canonical_serial,
    dumps,
    get_json,
    http_client_of,
    option_bool,
    option_int,
    target_domain,
)
from app.collectors.builtin.sources import CRTSH
from app.collectors.errors import PermanentCollectorError
from app.domain import (
    EntityType,
    Evidence,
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
from app.domain.validation import is_valid_domain

CRTSH_URL = "https://crt.sh/"

Names = list[tuple[str, NormalizedValue]]


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _entry_names(domain: str, entry: dict[str, Any]) -> Names:
    """(raw, normalized) for each distinct name inside the target domain."""
    found: dict[str, tuple[str, NormalizedValue]] = {}
    lines = [*str(entry.get("name_value", "")).splitlines(), str(entry.get("common_name", ""))]
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            norm = normalize_domain(raw)
        except ValueError:
            continue
        inside = norm.value == domain or norm.value.endswith(f".{domain}")
        if inside and is_valid_domain(norm.value):
            found.setdefault(norm.value, (raw, norm))
    return list(found.values())


class CrtshCollector(Collector):
    name: ClassVar[str] = "crtsh"
    description: ClassVar[str] = "Certificate Transparency entries and subdomains from crt.sh."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.DOMAIN})
    source: ClassVar[Source] = CRTSH
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=1, per_seconds=5)
    data_types: ClassVar[frozenset[FindingType]] = frozenset(
        {FindingType.CERTIFICATE, FindingType.SUBDOMAIN}
    )

    async def collect(self, target: Target) -> list[Finding]:
        domain = target_domain(target)
        _, data = await get_json(
            http_client_of(self.deps), CRTSH_URL, params={"q": f"%.{domain}", "output": "json"}
        )
        if data is None:
            return []
        if not isinstance(data, list):
            raise PermanentCollectorError("unexpected crt.sh response")

        now = self.deps.clock().astimezone(UTC)
        exclude_expired = option_bool(self.config.options, "exclude_expired", False)
        max_results = option_int(self.config.options, "max_results", 2000)
        entries = [e for e in data if isinstance(e, dict) and isinstance(e.get("id"), int)]
        entries.sort(key=lambda e: e["id"])
        findings: list[Finding] = []
        seen_serials: set[str] = set()
        seen_subdomains: set[str] = set()
        for entry in entries[:max_results]:
            not_after = _parse_time(entry.get("not_after"))
            expired = not_after is not None and not_after < now
            if exclude_expired and expired:
                continue
            evidence = self.new_evidence(
                target,
                kind=EvidenceKind.CT_LOG_ENTRY,
                content=dumps(entry),
                source_url=f"{CRTSH_URL}?id={entry['id']}",
                request_summary=f"crt.sh %.{domain}",
            )
            names = _entry_names(domain, entry)
            serial = canonical_serial(str(entry.get("serial_number", "")))
            if serial and serial not in seen_serials:
                seen_serials.add(serial)
                findings.append(
                    self._certificate(target, domain, entry, evidence, serial, names, expired)
                )
            for raw, norm in names:
                if norm.value == domain or norm.value in seen_subdomains:
                    continue
                seen_subdomains.add(norm.value)
                findings.append(
                    self.new_finding(
                        target,
                        type=FindingType.SUBDOMAIN,
                        value=raw,
                        raw_value=raw,
                        evidence=evidence,
                        normalized_value=norm.value,
                        normalization_steps=norm.steps,
                        relation_hint=RelationHint(
                            subject_type=EntityType.DOMAIN,
                            subject_value=domain,
                            relation=RelationType.HAS_SUBDOMAIN,
                        ),
                        metadata={"certificate_serial": serial, "ct_id": entry["id"]},
                    )
                )
        return findings

    def _certificate(
        self,
        target: Target,
        domain: str,
        entry: dict[str, Any],
        evidence: Evidence,
        serial: str,
        names: Names,
        expired: bool,
    ) -> Finding:
        metadata: dict[str, JsonValue] = {
            "serial": serial,
            "issuer": entry.get("issuer_name"),
            "not_before": entry.get("not_before"),
            "not_after": entry.get("not_after"),
            "sans": [*sorted(norm.value for _, norm in names)],
            "expired": expired,
            "ct_id": entry["id"],
        }
        return self.new_finding(
            target,
            type=FindingType.CERTIFICATE,
            value=serial,
            raw_value={"id": entry["id"], "serial_number": entry.get("serial_number")},
            evidence=evidence,
            relation_hint=RelationHint(
                subject_type=EntityType.DOMAIN,
                subject_value=domain,
                relation=RelationType.HAS_CERTIFICATE,
            ),
            metadata=metadata,
        )
