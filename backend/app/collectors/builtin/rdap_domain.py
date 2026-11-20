"""Domain registration data via RDAP (JSON over HTTPS), instead of WHOIS on port 43."""

from __future__ import annotations

from typing import Any, ClassVar

from pydantic import JsonValue

from app.analyzers.normalizers import normalize_domain, registrable_domain
from app.collectors.base import Collector
from app.collectors.builtin._support import (
    dumps,
    get_json,
    http_client_of,
    option_str,
    target_domain,
)
from app.collectors.builtin.sources import RDAP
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

DEFAULT_BOOTSTRAP_URL = "https://data.iana.org/rdap/dns.json"

# Process-wide cache of the IANA bootstrap: tld -> RDAP base URL (never fetched per call).
_BOOTSTRAP_CACHE: dict[str, dict[str, str]] = {}


def clear_bootstrap_cache() -> None:
    _BOOTSTRAP_CACHE.clear()


def parse_bootstrap(data: Any) -> dict[str, str]:
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, list):
        raise PermanentCollectorError("unexpected RDAP bootstrap format")
    mapping: dict[str, str] = {}
    for entry in services:
        try:
            tlds, urls = entry
            base = next((u for u in urls if str(u).startswith("https://")), urls[0])
        except (TypeError, ValueError, IndexError):
            continue
        for tld in tlds:
            mapping[str(tld).lower()] = str(base)
    return mapping


def _vcard_fields(entity: dict[str, Any]) -> dict[str, str]:
    fields: dict[str, str] = {}
    vcard = entity.get("vcardArray")
    items = vcard[1] if isinstance(vcard, list) and len(vcard) > 1 else []
    for item in items:
        if isinstance(item, list) and len(item) >= 4 and isinstance(item[3], str):
            fields.setdefault(str(item[0]).lower(), item[3])
    return fields


def _entity_with_role(data: dict[str, Any], role: str) -> dict[str, Any] | None:
    for entity in data.get("entities") or []:
        if isinstance(entity, dict) and role in (entity.get("roles") or []):
            return entity
    return None


class RdapDomainCollector(Collector):
    name: ClassVar[str] = "rdap_domain"
    description: ClassVar[str] = "Domain registration data (registrar, dates, status) via RDAP."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.DOMAIN})
    source: ClassVar[Source] = RDAP
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=1, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset(
        {FindingType.DOMAIN_REGISTRATION, FindingType.ORGANIZATION, FindingType.NS_RECORD}
    )

    async def collect(self, target: Target) -> list[Finding]:
        domain = target_domain(target)
        registrable = registrable_domain(domain) or domain
        client = http_client_of(self.deps)
        base = await self._rdap_base(registrable)
        if base is None:
            return []
        url = f"{base.rstrip('/')}/domain/{registrable}"
        _, data = await get_json(client, url)
        if data is None:
            return []  # 404: not registered / not served by this RDAP server
        if not isinstance(data, dict):
            raise PermanentCollectorError("unexpected RDAP response")
        return self._findings(target, registrable, url, data)

    async def _rdap_base(self, registrable: str) -> str | None:
        url = option_str(self.config.options, "bootstrap_url", DEFAULT_BOOTSTRAP_URL)
        mapping = _BOOTSTRAP_CACHE.get(url)
        if mapping is None:
            _, data = await get_json(http_client_of(self.deps), url)
            mapping = parse_bootstrap(data)
            _BOOTSTRAP_CACHE[url] = mapping
        return mapping.get(registrable.rsplit(".", 1)[-1])

    @staticmethod
    def _hint(domain: str, relation: RelationType) -> RelationHint:
        return RelationHint(subject_type=EntityType.DOMAIN, subject_value=domain, relation=relation)

    def _findings(
        self, target: Target, domain: str, url: str, data: dict[str, Any]
    ) -> list[Finding]:
        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.RDAP_RESPONSE,
            content=dumps(data),
            source_url=url,
            request_summary=f"RDAP domain {domain}",
        )
        events: dict[str, JsonValue] = {
            str(e.get("eventAction")): e.get("eventDate")
            for e in data.get("events") or []
            if isinstance(e, dict)
        }
        registrar = _entity_with_role(data, "registrar")
        registrant = _entity_with_role(data, "registrant")
        registrant_fields = _vcard_fields(registrant) if registrant else {}
        redacted = registrant is None or (
            "redacted" in dumps(registrant).lower() or not registrant_fields.get("org")
        )
        status: list[JsonValue] = [s for s in data.get("status") or [] if isinstance(s, str)]
        meta: dict[str, JsonValue] = {
            "registrar": _vcard_fields(registrar).get("fn") if registrar else None,
            "created": events.get("registration"),
            "expires": events.get("expiration"),
            "status": status,
            "registrant_redacted": redacted,
        }
        findings = [
            self.new_finding(
                target,
                type=FindingType.DOMAIN_REGISTRATION,
                value=domain,
                raw_value={"events": events, "status": status},
                evidence=evidence,
                metadata=meta,
            )
        ]
        org = registrant_fields.get("org")
        if org and not redacted:  # organizations only: personal registrant names are not kept
            findings.append(
                self.new_finding(
                    target,
                    type=FindingType.ORGANIZATION,
                    value=org,
                    raw_value=org,
                    evidence=evidence,
                    relation_hint=self._hint(domain, RelationType.REGISTERED_BY),
                    metadata={"role": "registrant"},
                )
            )
        seen: set[str] = set()
        for ns in data.get("nameservers") or []:
            raw = ns.get("ldhName") if isinstance(ns, dict) else None
            if not isinstance(raw, str) or not raw:
                continue
            try:
                norm = normalize_domain(raw)
            except ValueError:
                continue
            if norm.value in seen:
                continue
            seen.add(norm.value)
            findings.append(
                self.new_finding(
                    target,
                    type=FindingType.NS_RECORD,
                    value=raw,
                    raw_value=raw,
                    evidence=evidence,
                    normalized_value=norm.value,
                    normalization_steps=norm.steps,
                    relation_hint=self._hint(domain, RelationType.NAME_SERVED_BY),
                )
            )
        return findings
