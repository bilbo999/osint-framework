"""IP registration data via RDAP: network block, owning organization and registration country."""

from __future__ import annotations

import ipaddress
from typing import Any, ClassVar

from pydantic import JsonValue

from app.analyzers.normalizers import normalize_ip
from app.collectors.base import Collector
from app.collectors.builtin._support import dumps, get_json, http_client_of, option_str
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

DEFAULT_BOOTSTRAP_V4 = "https://data.iana.org/rdap/ipv4.json"
DEFAULT_BOOTSTRAP_V6 = "https://data.iana.org/rdap/ipv6.json"

IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

# Process-wide cache of IANA bootstraps: url -> [(network, RDAP base URL)].
_BOOTSTRAP_CACHE: dict[str, list[tuple[IpNetwork, str]]] = {}


def clear_bootstrap_cache() -> None:
    _BOOTSTRAP_CACHE.clear()


def parse_ip_bootstrap(data: Any) -> list[tuple[IpNetwork, str]]:
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, list):
        raise PermanentCollectorError("unexpected RDAP bootstrap format")
    entries: list[tuple[IpNetwork, str]] = []
    for entry in services:
        try:
            prefixes, urls = entry
            base = next((u for u in urls if str(u).startswith("https://")), urls[0])
            for prefix in prefixes:
                entries.append((ipaddress.ip_network(prefix, strict=False), str(base)))
        except (TypeError, ValueError, IndexError):
            continue
    return entries


def _vcard_fields(entity: dict[str, Any]) -> dict[str, str]:
    vcard = entity.get("vcardArray")
    items = vcard[1] if isinstance(vcard, list) and len(vcard) > 1 else []
    fields: dict[str, str] = {}
    for item in items:
        if isinstance(item, list) and len(item) >= 4 and isinstance(item[3], str):
            fields.setdefault(str(item[0]).lower(), item[3])
    return fields


class RdapIpCollector(Collector):
    name: ClassVar[str] = "rdap_ip"
    description: ClassVar[str] = "IP network registration (block, organization, country) via RDAP."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.IP_ADDRESS})
    source: ClassVar[Source] = RDAP
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=1, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset(
        {FindingType.NETWORK_REGISTRATION, FindingType.ORGANIZATION, FindingType.GEOLOCATION}
    )

    async def collect(self, target: Target) -> list[Finding]:
        ip = normalize_ip(target.value).value
        address = ipaddress.ip_address(ip)
        client = http_client_of(self.deps)
        base = await self._rdap_base(address)
        if base is None:
            return []
        url = f"{base.rstrip('/')}/ip/{ip}"
        _, data = await get_json(client, url)
        if data is None:
            return []
        if not isinstance(data, dict):
            raise PermanentCollectorError("unexpected RDAP response")
        return self._findings(target, ip, url, data)

    async def _rdap_base(
        self, address: ipaddress.IPv4Address | ipaddress.IPv6Address
    ) -> str | None:
        key = "bootstrap_url" if address.version == 4 else "bootstrap_url_v6"
        default = DEFAULT_BOOTSTRAP_V4 if address.version == 4 else DEFAULT_BOOTSTRAP_V6
        url = option_str(self.config.options, key, default)
        entries = _BOOTSTRAP_CACHE.get(url)
        if entries is None:
            _, data = await get_json(http_client_of(self.deps), url)
            entries = parse_ip_bootstrap(data)
            _BOOTSTRAP_CACHE[url] = entries
        matches = [(net, base) for net, base in entries if address in net]
        if not matches:
            return None
        return max(matches, key=lambda m: m[0].prefixlen)[1]

    def _findings(self, target: Target, ip: str, url: str, data: dict[str, Any]) -> list[Finding]:
        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.RDAP_RESPONSE,
            content=dumps(data),
            source_url=url,
            request_summary=f"RDAP ip {ip}",
        )
        cidrs = [
            f"{c.get('v4prefix') or c.get('v6prefix')}/{c.get('length')}"
            for c in data.get("cidr0_cidrs") or []
            if isinstance(c, dict) and (c.get("v4prefix") or c.get("v6prefix"))
        ]
        start, end = data.get("startAddress"), data.get("endAddress")
        block = cidrs[0] if cidrs else (f"{start} - {end}" if start and end else None)
        if block is None:
            raise PermanentCollectorError("RDAP response without network range")
        meta: dict[str, JsonValue] = {
            "handle": data.get("handle"),
            "name": data.get("name"),
            "type": data.get("type"),
            "country": data.get("country"),
            "start_address": start,
            "end_address": end,
            "cidrs": [*cidrs],
        }
        findings = [
            self.new_finding(
                target,
                type=FindingType.NETWORK_REGISTRATION,
                value=block,
                raw_value={"handle": data.get("handle"), "range": [start, end]},
                evidence=evidence,
                metadata=meta,
            )
        ]
        country = data.get("country")
        if isinstance(country, str) and country:
            findings.append(
                self.new_finding(
                    target,
                    type=FindingType.GEOLOCATION,
                    value=country.upper(),
                    raw_value=country,
                    evidence=evidence,
                    metadata={"basis": "registration", "approximate": True},
                )
            )
        seen: set[str] = set()
        for entity in data.get("entities") or []:
            if not isinstance(entity, dict):
                continue
            fields = _vcard_fields(entity)
            if fields.get("kind", "").lower() == "individual":
                continue  # personal data of an individual is not kept (SPECS.md §33)
            name = fields.get("fn")
            roles = [r for r in entity.get("roles") or [] if isinstance(r, str)]
            if not name or name in seen or "registrant" not in roles:
                continue
            seen.add(name)
            findings.append(
                self.new_finding(
                    target,
                    type=FindingType.ORGANIZATION,
                    value=name,
                    raw_value=name,
                    evidence=evidence,
                    relation_hint=RelationHint(
                        subject_type=EntityType.IP_ADDRESS,
                        subject_value=ip,
                        relation=RelationType.REGISTERED_BY,
                    ),
                    metadata={"roles": [*roles]},
                )
            )
        return findings
