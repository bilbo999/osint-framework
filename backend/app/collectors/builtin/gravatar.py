"""Gravatar public profile lookup by the SHA-256 hash of the normalized email."""

from __future__ import annotations

import hashlib
from typing import ClassVar

from pydantic import JsonValue

from app.analyzers.normalizers import normalize_email
from app.collectors.base import Collector
from app.collectors.builtin._support import (
    dumps,
    get_json,
    http_client_of,
    option_bool,
    option_str,
)
from app.collectors.builtin.sources import GRAVATAR
from app.collectors.errors import PermanentCollectorError
from app.domain import EvidenceKind, Finding, FindingType, RateLimit, Source, Target, TargetType

DEFAULT_API_URL = "https://api.gravatar.com/v3/profiles"


def email_hash(email: str) -> str:
    """SHA-256 of the normalized (trimmed, lower-cased) address, as Gravatar's current API uses."""
    return hashlib.sha256(normalize_email(email).value.encode("utf-8")).hexdigest()


class GravatarCollector(Collector):
    name: ClassVar[str] = "gravatar"
    description: ClassVar[str] = "Gravatar public profile associated with an email address."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.EMAIL})
    source: ClassVar[Source] = GRAVATAR
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=5, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset({FindingType.GRAVATAR_PROFILE})

    async def collect(self, target: Target) -> list[Finding]:
        digest = email_hash(target.value)  # the address itself is never sent
        url = f"{option_str(self.config.options, 'api_url', DEFAULT_API_URL)}/{digest}"
        _, data = await get_json(http_client_of(self.deps), url)
        if data is None:
            return []
        if not isinstance(data, dict):
            raise PermanentCollectorError("unexpected Gravatar response")

        # Minimization (SPECS.md §20/§33): public identifiers only; free-text profile fields
        # are kept only when explicitly enabled.
        kept: dict[str, JsonValue] = {
            "hash": digest,
            "profile_url": data.get("profile_url"),
            "avatar_url": data.get("avatar_url"),
        }
        if option_bool(self.config.options, "include_profile_fields", False):
            kept["display_name"] = data.get("display_name")
            kept["location"] = data.get("location")
        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.API_RESPONSE,
            content=dumps(kept),
            source_url=url,
            request_summary="Gravatar profile lookup by SHA-256 hash",
        )
        return [
            self.new_finding(
                target,
                type=FindingType.GRAVATAR_PROFILE,
                value=digest,
                raw_value=kept,
                evidence=evidence,
                metadata={**kept, "hash_algorithm": "sha256"},
            )
        ]
