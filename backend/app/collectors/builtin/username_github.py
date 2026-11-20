"""GitHub account presence for a username (public REST API; token optional)."""

from __future__ import annotations

import re
from typing import ClassVar
from urllib.parse import quote

from pydantic import JsonValue

from app.analyzers.normalizers import normalize_username
from app.collectors.base import Collector
from app.collectors.builtin._support import (
    dumps,
    http_client_of,
    option_bool,
)
from app.collectors.builtin.sources import GITHUB_API
from app.collectors.errors import PermanentCollectorError, RateLimitedError
from app.collectors.http import mapped_http_errors, raise_for_status_mapped
from app.domain import EvidenceKind, Finding, FindingType, RateLimit, Source, Target, TargetType

API_URL = "https://api.github.com/users"
_GITHUB_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_COUNTERS = ("public_repos", "public_gists", "followers", "following")
_OPTIONAL_FIELDS = ("name", "company", "location", "blog")


class UsernameGithubCollector(Collector):
    name: ClassVar[str] = "username_github"
    description: ClassVar[str] = "Whether a GitHub account exists for the username (public API)."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.USERNAME})
    source: ClassVar[Source] = GITHUB_API
    requires_api_key: ClassVar[bool] = False
    api_key_env: ClassVar[str | None] = "OSINT_GITHUB_TOKEN"  # optional: raises the quota
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=60, per_seconds=3600)
    data_types: ClassVar[frozenset[FindingType]] = frozenset({FindingType.ACCOUNT_PRESENCE})

    async def collect(self, target: Target) -> list[Finding]:
        username = normalize_username(target.value).value
        if not _GITHUB_LOGIN.match(username):
            return []  # not a possible GitHub login: nothing to look up
        url = f"{API_URL}/{quote(username, safe='')}"
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        token = self.deps.api_key
        if token is not None and token.get_secret_value():
            headers["Authorization"] = f"Bearer {token.get_secret_value()}"
        with mapped_http_errors():
            response = await http_client_of(self.deps).get(url, headers=headers)
        if response.status_code == 403 and response.headers.get("x-ratelimit-remaining") == "0":
            reset = response.headers.get("x-ratelimit-reset", "")
            wait = (
                max(0.0, float(reset) - self.deps.clock().timestamp()) if reset.isdigit() else None
            )
            raise RateLimitedError("GitHub rate limit exhausted", retry_after=wait)
        raise_for_status_mapped(response)
        if response.status_code == 404:
            return []
        try:
            data = response.json()
        except ValueError as exc:
            raise PermanentCollectorError("invalid JSON in response") from exc
        if not isinstance(data, dict) or not isinstance(data.get("login"), str):
            raise PermanentCollectorError("unexpected GitHub response")

        # Minimization (SPECS.md §20/§33): only these fields are stored, in evidence too.
        kept: dict[str, JsonValue] = {
            "service": "github",
            "login": data["login"],
            "profile_url": data.get("html_url"),
            "created_at": data.get("created_at"),
            **{key: data.get(key) for key in _COUNTERS},
        }
        if option_bool(self.config.options, "include_profile_fields", False):
            kept.update({key: data.get(key) for key in _OPTIONAL_FIELDS})
        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.API_RESPONSE,
            content=dumps(kept),
            source_url=url,
            request_summary=f"GitHub users/{username}",
        )
        return [
            self.new_finding(
                target,
                type=FindingType.ACCOUNT_PRESENCE,
                value=f"github:{data['login']}",
                raw_value=kept,
                evidence=evidence,
                metadata=kept,
            )
        ]
