"""Breach exposure of an email (names and data classes only) via Have I Been Pwned."""

from __future__ import annotations

from datetime import UTC
from typing import ClassVar

from pydantic import JsonValue

from app.analyzers.normalizers import normalize_email
from app.collectors.adapters.hibp import HibpClient, HttpHibpClient
from app.collectors.base import Collector, CollectorDependencies
from app.collectors.builtin._support import dumps, http_client_of, required_int
from app.collectors.builtin.sources import HIBP
from app.collectors.errors import MissingApiKeyError
from app.core.config import CollectorConfig
from app.domain import EvidenceKind, Finding, FindingType, RateLimit, Source, Target, TargetType


class HibpBreachesCollector(Collector):
    name: ClassVar[str] = "hibp_breaches"
    description: ClassVar[str] = "Breaches (names and data classes only) that include an email."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.EMAIL})
    source: ClassVar[Source] = HIBP
    requires_api_key: ClassVar[bool] = True
    api_key_env: ClassVar[str | None] = "OSINT_HIBP_API_KEY"
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=10, per_seconds=60)
    data_types: ClassVar[frozenset[FindingType]] = frozenset({FindingType.BREACH_EXPOSURE})

    def __init__(
        self,
        config: CollectorConfig,
        deps: CollectorDependencies | None = None,
        client: HibpClient | None = None,
    ) -> None:
        super().__init__(config, deps)
        self._client = client

    def _get_client(self) -> HibpClient:
        if self._client is not None:
            return self._client
        key = self.deps.api_key
        if key is None or not key.get_secret_value():
            raise MissingApiKeyError("OSINT_HIBP_API_KEY is not configured")
        return HttpHibpClient(http_client_of(self.deps), key)

    async def collect(self, target: Target) -> list[Finding]:
        email = normalize_email(target.value).value
        breaches = await self._get_client().breached_account(email)
        old_years = required_int(self.config.options, "old_breach_years")
        today = self.deps.clock().astimezone(UTC).date()
        findings: list[Finding] = []
        for breach in sorted(breaches, key=lambda b: (b.breach_date, b.name)):
            payload = breach.model_dump(mode="json")
            evidence = self.new_evidence(
                target,
                kind=EvidenceKind.API_RESPONSE,
                content=dumps(payload),
                request_summary="HIBP breachedaccount lookup",  # the email is not echoed
            )
            try:
                threshold = today.replace(year=today.year - old_years)
            except ValueError:  # 29 February
                threshold = today.replace(year=today.year - old_years, day=28)
            meta: dict[str, JsonValue] = {
                "title": breach.title,
                "domain": breach.domain,
                "breach_date": breach.breach_date.isoformat(),
                "data_classes": [*breach.data_classes],
                "is_verified": breach.is_verified,
                "older_than_5_years": breach.breach_date < threshold,
                "old_breach_years": old_years,
            }
            findings.append(
                self.new_finding(
                    target,
                    type=FindingType.BREACH_EXPOSURE,
                    value=breach.name,
                    raw_value=payload,
                    evidence=evidence,
                    metadata=meta,
                )
            )
        return findings
