"""GeoIP lookup adapters: a protocol, the MaxMind GeoLite2 reader and a synthetic mock.

`maxminddb` is imported lazily and is NOT a hard dependency: install it (and provide a
GeoLite2 database, which is licensed separately) only if you enable `geoip_maxmind`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from app.collectors.errors import PermanentCollectorError

DEMO_DATA_DIR = Path(__file__).resolve().parents[2] / "demo" / "data"


class GeoIpRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    country_iso: str
    city: str | None = None
    accuracy_radius_km: int | None = None


class GeoIpReader(Protocol):
    def lookup(self, ip: str) -> GeoIpRecord | None:
        """Approximate location of `ip`, or None if the database has no entry."""
        ...


class MaxMindReader:
    """Reads a local GeoLite2-City `.mmdb` file."""

    def __init__(self, database_path: Path) -> None:
        self._path = database_path
        self._reader: Any = None

    def _open(self) -> Any:
        if self._reader is None:
            try:
                import maxminddb
            except ImportError as exc:
                raise PermanentCollectorError(
                    "the 'maxminddb' package is required for geoip_maxmind"
                ) from exc
            if not self._path.is_file():
                raise PermanentCollectorError("GeoLite2 database file not found")
            self._reader = maxminddb.open_database(str(self._path))
        return self._reader

    def lookup(self, ip: str) -> GeoIpRecord | None:
        data = self._open().get(ip)
        if not isinstance(data, dict):
            return None
        country = (data.get("country") or {}).get("iso_code")
        if not country:
            return None
        city_names = (data.get("city") or {}).get("names") or {}
        radius = (data.get("location") or {}).get("accuracy_radius")
        return GeoIpRecord(
            country_iso=country,
            city=city_names.get("en"),
            accuracy_radius_km=radius if isinstance(radius, int) else None,
        )

    def close(self) -> None:
        if self._reader is not None:
            self._reader.close()
            self._reader = None


class MockGeoIpReader:
    """Serves synthetic records (default: app/demo/data/geoip_mock.json); never any network."""

    def __init__(self, data: Mapping[str, Mapping[str, Any]] | None = None) -> None:
        if data is None:
            data = json.loads((DEMO_DATA_DIR / "geoip_mock.json").read_text(encoding="utf-8"))
        self._data = data

    def lookup(self, ip: str) -> GeoIpRecord | None:
        entry = self._data.get(ip)
        return GeoIpRecord.model_validate(dict(entry)) if entry else None
