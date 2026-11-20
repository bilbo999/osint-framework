from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
import respx

from app.collectors.builtin.crtsh import CRTSH_URL, CrtshCollector
from app.collectors.errors import PermanentCollectorError, TransientCollectorError
from app.core.config import CollectorConfig
from app.domain import EvidenceKind, FindingType, RelationType, Target
from tests.conftest import FIXTURES_DIR
from tests.unit.collectors.builtin.conftest import build

ENTRIES: list[dict[str, Any]] = json.loads(
    (FIXTURES_DIR / "responses" / "crtsh_example_com.json").read_text(encoding="utf-8")
)


def collector(
    config_for: Callable[[str], CollectorConfig], client: httpx.AsyncClient, **options: Any
) -> CrtshCollector:
    config = config_for("crtsh")
    config = config.model_copy(update={"options": {**config.options, **options}})
    return build(CrtshCollector, config, http_client=client)


@respx.mock
async def test_subdomains_and_certificates(
    config_for: Callable[[str], CollectorConfig],
    http_client: httpx.AsyncClient,
    domain_target: Target,
) -> None:
    route = respx.get(CRTSH_URL).mock(return_value=httpx.Response(200, json=ENTRIES))
    c = collector(config_for, http_client)
    findings = c.validate_output(domain_target, await c.collect(domain_target))

    assert route.calls.last.request.url.params["q"] == "%.example.com"
    subs = [f for f in findings if f.type is FindingType.SUBDOMAIN]
    # deduplicated (www appears twice), wildcard stripped, apex and foreign names ignored
    assert sorted(f.normalized_value for f in subs) == ["mail.example.com", "www.example.com"]
    www = next(f for f in subs if f.normalized_value == "www.example.com")
    assert www.relation_hint is not None
    assert www.relation_hint.relation is RelationType.HAS_SUBDOMAIN
    assert www.evidence is not None
    assert www.evidence.kind is EvidenceKind.CT_LOG_ENTRY
    assert www.source_url == "https://crt.sh/?id=1001"

    certs = [f for f in findings if f.type is FindingType.CERTIFICATE]
    assert [f.value for f in certs] == ["0a1b2c3d4e5f", "f0e1d2c3b4a5968778"]  # serial deduped
    assert certs[0].metadata["expired"] is False  # clock is 2026-01-15
    assert certs[1].metadata["expired"] is True
    assert certs[0].metadata["sans"] == ["example.com", "www.example.com"]
    assert certs[0].relation_hint is not None
    assert certs[0].relation_hint.relation is RelationType.HAS_CERTIFICATE
    assert all("@" not in f.normalized_value for f in findings)


@respx.mock
async def test_exclude_expired_and_max_results(
    config_for: Callable[[str], CollectorConfig],
    http_client: httpx.AsyncClient,
    domain_target: Target,
) -> None:
    respx.get(CRTSH_URL).mock(return_value=httpx.Response(200, json=ENTRIES))
    fresh = await collector(config_for, http_client, exclude_expired=True).collect(domain_target)
    assert {f.value for f in fresh if f.type is FindingType.CERTIFICATE} == {"0a1b2c3d4e5f"}
    assert "mail.example.com" not in {f.normalized_value for f in fresh}

    limited = await collector(config_for, http_client, max_results=1).collect(domain_target)
    assert {f.normalized_value for f in limited if f.type is FindingType.SUBDOMAIN} == {
        "www.example.com"
    }


@respx.mock
async def test_empty_and_404_are_empty(
    config_for: Callable[[str], CollectorConfig],
    http_client: httpx.AsyncClient,
    domain_target: Target,
) -> None:
    respx.get(CRTSH_URL).mock(return_value=httpx.Response(200, json=[]))
    assert await collector(config_for, http_client).collect(domain_target) == []
    respx.get(CRTSH_URL).mock(return_value=httpx.Response(404))
    assert await collector(config_for, http_client).collect(domain_target) == []


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(502), TransientCollectorError),
        (httpx.Response(200, text="<html>Bad gateway</html>"), PermanentCollectorError),
        (httpx.Response(200, json={"error": "x"}), PermanentCollectorError),
    ],
)
@respx.mock
async def test_errors(
    config_for: Callable[[str], CollectorConfig],
    http_client: httpx.AsyncClient,
    domain_target: Target,
    response: httpx.Response,
    error: type[Exception],
) -> None:
    respx.get(CRTSH_URL).mock(return_value=response)
    with pytest.raises(error):
        await collector(config_for, http_client).collect(domain_target)


@respx.mock
async def test_transport_error_is_transient(
    config_for: Callable[[str], CollectorConfig],
    http_client: httpx.AsyncClient,
    domain_target: Target,
) -> None:
    respx.get(CRTSH_URL).mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(TransientCollectorError):
        await collector(config_for, http_client).collect(domain_target)
