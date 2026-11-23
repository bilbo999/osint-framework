"""Technologies a user-supplied URL declares about itself (disabled by default).

A single GET to the URL the user gave (at most `max_redirects` redirects, at most
`max_body_bytes` of the body downloaded) and only three self-declared hints are extracted: the
`Server` and `X-Powered-By` headers and `<meta name="generator">`. No crawling, no probing of
other paths, no fingerprinting tricks.

The URL is user input, so every request (the first one and each redirect) goes through the
network guard: only globally routable addresses are contacted, never 127.0.0.1, 169.254.169.254
or an internal host (see `app.collectors.netguard`).
"""

from __future__ import annotations

import re
from typing import ClassVar
from urllib.parse import urljoin

import httpx

from app.analyzers.normalizers import normalize_url
from app.collectors.base import Collector
from app.collectors.builtin._support import dumps, http_client_of, network_guard_of, option_int
from app.collectors.builtin.sources import HTTP_PUBLIC
from app.collectors.errors import TargetInputError
from app.collectors.http import (
    STREAM_BODY,
    mapped_http_errors,
    raise_for_status_mapped,
    read_capped,
)
from app.collectors.netguard import NetworkGuard, guarded_get
from app.domain import EvidenceKind, Finding, FindingType, RateLimit, Source, Target, TargetType

_GENERATOR = re.compile(
    r"<meta\s+[^>]*name\s*=\s*[\"']generator[\"'][^>]*content\s*=\s*[\"']([^\"']{1,200})[\"']",
    re.IGNORECASE,
)
_GENERATOR_REVERSED = re.compile(
    r"<meta\s+[^>]*content\s*=\s*[\"']([^\"']{1,200})[\"'][^>]*name\s*=\s*[\"']generator[\"']",
    re.IGNORECASE,
)
_REDIRECTS = {301, 302, 303, 307, 308}


class HttpTechnologiesCollector(Collector):
    name: ClassVar[str] = "http_technologies"
    description: ClassVar[str] = "Self-declared server technologies of a URL (headers, generator)."
    supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.URL})
    source: ClassVar[Source] = HTTP_PUBLIC
    rate_limit: ClassVar[RateLimit] = RateLimit(requests=1, per_seconds=1)
    data_types: ClassVar[frozenset[FindingType]] = frozenset({FindingType.TECHNOLOGY})

    async def collect(self, target: Target) -> list[Finding]:
        max_redirects = option_int(self.config.options, "max_redirects", 3)
        max_bytes = option_int(self.config.options, "max_body_bytes", 64 * 1024)
        client = http_client_of(self.deps)
        url = normalize_url(target.value).value
        response, final_url = await self._fetch(
            client, network_guard_of(self.deps), url, max_redirects
        )
        try:
            raise_for_status_mapped(response)
            if response.status_code == 404:
                return []
            with mapped_http_errors():
                content = await read_capped(response, max_bytes, truncate=True)
        finally:
            await response.aclose()

        headers = {
            name: response.headers[name]
            for name in ("server", "x-powered-by")
            if response.headers.get(name)
        }
        body = content.decode("utf-8", errors="ignore")
        generator = _GENERATOR.search(body) or _GENERATOR_REVERSED.search(body)
        hints: list[tuple[str, str]] = [(k, v) for k, v in headers.items()]
        if generator:
            hints.append(("generator", generator.group(1)))
        if not hints:
            return []

        evidence = self.new_evidence(
            target,
            kind=EvidenceKind.HTTP_RESPONSE,
            content=dumps(
                {
                    "status": response.status_code,
                    "final_url": final_url,
                    "hints": dict(hints),
                }
            ),
            content_type="application/json",
            source_url=final_url,
            request_summary="HTTP GET (self-declared technology hints only)",
        )
        findings: list[Finding] = []
        seen: set[str] = set()
        for kind, text in hints:
            value = text.strip()[:200]
            if not value or value.lower() in seen:
                continue
            seen.add(value.lower())
            findings.append(
                self.new_finding(
                    target,
                    type=FindingType.TECHNOLOGY,
                    value=value,
                    raw_value={"source": kind, "value": text},
                    evidence=evidence,
                    metadata={"declared_by": kind.replace("-", "_"), "url": url},
                )
            )
        return findings

    @staticmethod
    async def _fetch(
        client: httpx.AsyncClient, guard: NetworkGuard, url: str, max_redirects: int
    ) -> tuple[httpx.Response, str]:
        """One GET, following at most `max_redirects` redirects (only to http/https). Returns the
        response (body not read) and the URL it answered. Each hop is validated by the guard."""
        for _ in range(max_redirects + 1):
            with mapped_http_errors():
                response = await guarded_get(
                    client, guard, url, stream=True, extensions={STREAM_BODY: True}
                )
            location = response.headers.get("location")
            if response.status_code not in _REDIRECTS or not location:
                return response, url
            await response.aclose()
            url = urljoin(url, location)
            if not url.lower().startswith(("http://", "https://")):
                raise TargetInputError("redirect to a non-http(s) URL")
        raise TargetInputError("too many redirects")
