"""Approximate IP geolocation from a local GeoLite2 database (disabled by default)."""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

from pydantic import JsonValue

from app.analyzers.normalizers import normalize_ip
from app.collectors.adapters.geoip import GeoIpReader, MaxMindReader
from app.collectors.base import Collector, CollectorDependencies
from app.collectors.builtin._support import dumps, option_str
from app.collectors.builtin.sources import MAXMIND_GEOLITE2
from app.core.config import CollectorConfig
from app.core.settings import REPO_ROOT
from app.domain import EvidenceKind, Finding, FindingType, RateLimit, Source, Target, TargetType


class GeoIpMaxmindCollector(Collector):
    name: ClassVar[str] = "geoip_maxmind"
    description: ClassVar[str] = "Approximate IP geolocation (local MaxMind GeoLite2 database)."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.IP_ADDRESS})
    source: ClassVar[Source] = MAXMIND_GEOLITE2
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=100, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset({FindingType.GEOLOCATION})

    def __init__(
        self,
        config: CollectorConfig,
        deps: CollectorDependencies | None = None,
        reader: GeoIpReader | None = None,
    ) -> None:
        super().__init__(config, deps)
        self._reader = reader

    def _get_reader(self) -> GeoIpReader:
        if self._reader is None:
            path = Path(
                option_str(self.config.options, "database_path", "var/geoip/GeoLite2-City.mmdb")
            )
            self._reader = MaxMindReader(path if path.is_absolute() else REPO_ROOT / path)
        return self._reader

    async def collect(self, target: Target) -> list[Finding]:
        ip = normalize_ip(target.value).value
        record = self._get_reader().lookup(ip)
        if record is None:
            return []
        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.COMPUTED,
            content=dumps(record.model_dump(mode="json")),
            content_type="application/json",
            request_summary=f"GeoLite2 lookup {ip}",
        )
        value = f"{record.country_iso}, {record.city}" if record.city else record.country_iso
        meta: dict[str, JsonValue] = {
            "country_iso": record.country_iso,
            "city": record.city,
            "accuracy_radius_km": record.accuracy_radius_km,
            "basis": "geoip_database",
            "approximate": True,
        }
        return [
            self.new_finding(
                target,
                type=FindingType.GEOLOCATION,
                value=value,
                raw_value=record.model_dump(mode="json"),
                evidence=evidence,
                metadata=meta,
            )
        ]
