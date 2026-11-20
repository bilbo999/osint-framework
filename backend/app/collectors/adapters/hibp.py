"""Have I Been Pwned adapter: breach NAMES and data classes for an account (API v3).

Only `breachedaccount` is used. Pwned Passwords is never queried and no credential data is
ever requested or stored (SPECS.md §33). The API key travels only in the `hibp-api-key`
request header: it is never part of a returned model, evidence, metadata or log.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from typing import Any, Protocol
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, SecretStr

from app.collectors.adapters.geoip import DEMO_DATA_DIR
from app.collectors.errors import PermanentCollectorError
from app.collectors.http import mapped_http_errors, raise_for_status_mapped

HIBP_API_URL = "https://haveibeenpwned.com/api/v3"


class HibpBreach(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    title: str
    domain: str | None = None
    breach_date: date
    data_classes: list[str]
    is_verified: bool


class HibpClient(Protocol):
    async def breached_account(self, account: str) -> list[HibpBreach]:
        """Breaches that include `account`; [] if it appears in none (HTTP 404)."""
        ...


class HttpHibpClient:
    """Real client over the shared `httpx.AsyncClient` (a key is mandatory)."""

    def __init__(
        self, client: httpx.AsyncClient, api_key: SecretStr, base_url: str = HIBP_API_URL
    ) -> None:
        self._client = client
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    async def breached_account(self, account: str) -> list[HibpBreach]:
        url = f"{self._base_url}/breachedaccount/{quote(account, safe='')}"
        with mapped_http_errors():
            response = await self._client.get(
                url,
                params={"truncateResponse": "false"},
                headers={"hibp-api-key": self._api_key.get_secret_value()},
            )
        raise_for_status_mapped(response)
        if response.status_code == 404:
            return []
        try:
            items = response.json()
            return [
                HibpBreach(
                    name=item["Name"],
                    title=item.get("Title") or item["Name"],
                    domain=item.get("Domain") or None,
                    breach_date=date.fromisoformat(item["BreachDate"]),
                    data_classes=list(item.get("DataClasses") or []),
                    is_verified=bool(item.get("IsVerified", False)),
                )
                for item in items
            ]
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise PermanentCollectorError("unexpected HIBP response") from exc


class MockHibpClient:
    """Synthetic breaches keyed by email (default: app/demo/data/hibp_mock.json); no network."""

    def __init__(self, data: Mapping[str, list[Mapping[str, Any]]] | None = None) -> None:
        if data is None:
            data = json.loads((DEMO_DATA_DIR / "hibp_mock.json").read_text(encoding="utf-8"))
        self._data = data

    async def breached_account(self, account: str) -> list[HibpBreach]:
        return [HibpBreach.model_validate(dict(b)) for b in self._data.get(account.lower(), [])]
