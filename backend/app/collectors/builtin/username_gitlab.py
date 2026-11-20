"""GitLab account presence for a username (public REST API, no authentication)."""

from __future__ import annotations

from typing import ClassVar

from pydantic import JsonValue

from app.analyzers.normalizers import normalize_username
from app.collectors.base import Collector
from app.collectors.builtin._support import dumps, get_json, http_client_of, option_bool
from app.collectors.builtin.sources import GITLAB_API
from app.collectors.errors import PermanentCollectorError
from app.domain import EvidenceKind, Finding, FindingType, RateLimit, Source, Target, TargetType

API_URL = "https://gitlab.com/api/v4/users"


class UsernameGitlabCollector(Collector):
    name: ClassVar[str] = "username_gitlab"
    description: ClassVar[str] = "Whether a GitLab account exists for the username (public API)."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.USERNAME})
    source: ClassVar[Source] = GITLAB_API
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=1, per_seconds=2)
    data_types: ClassVar[frozenset[FindingType]] = frozenset({FindingType.ACCOUNT_PRESENCE})

    async def collect(self, target: Target) -> list[Finding]:
        username = normalize_username(target.value).value
        _, data = await get_json(http_client_of(self.deps), API_URL, params={"username": username})
        if data is None:
            return []
        if not isinstance(data, list):
            raise PermanentCollectorError("unexpected GitLab response")
        # The endpoint returns a list: empty means "no such user", not an error.
        match = next(
            (
                u
                for u in data
                if isinstance(u, dict) and str(u.get("username", "")).lower() == username
            ),
            None,
        )
        if match is None:
            return []

        # Minimization (SPECS.md §20/§33): only these fields are stored, in evidence too.
        kept: dict[str, JsonValue] = {
            "service": "gitlab",
            "login": match["username"],
            "profile_url": match.get("web_url"),
            "created_at": match.get("created_at"),
            "state": match.get("state"),
        }
        if option_bool(self.config.options, "include_profile_fields", False):
            kept["name"] = match.get("name")
        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.API_RESPONSE,
            content=dumps(kept),
            source_url=f"{API_URL}?username={username}",
            request_summary=f"GitLab users?username={username}",
        )
        return [
            self.new_finding(
                target,
                type=FindingType.ACCOUNT_PRESENCE,
                value=f"gitlab:{match['username']}",
                raw_value=kept,
                evidence=evidence,
                metadata=kept,
            )
        ]
