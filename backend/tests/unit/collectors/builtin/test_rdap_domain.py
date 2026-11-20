from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from uuid import UUID

import httpx
import pytest
import respx

from app.collectors.builtin.rdap_domain import RdapDomainCollector
from app.collectors.errors import PermanentCollectorError, RateLimitedError, TransientCollectorError
from app.core.config import CollectorConfig
from app.domain import FindingType, RelationType, Target, TargetType
from tests.conftest import FIXTURES_DIR
from tests.unit.collectors.builtin.conftest import build

BOOTSTRAP = "https://data.iana.org/rdap/dns.json"
DOMAIN_URL = "https://rdap.example.net/rdap/domain/example.com"


def load(name: str) -> Any:
    return json.loads((FIXTURES_DIR / "responses" / name).read_text(encoding="utf-8"))


def collector(
    config_for: Callable[[str], CollectorConfig], client: httpx.AsyncClient
) -> RdapDomainCollector:
    return build(RdapDomainCollector, config_for("rdap_domain"), http_client=client)


def mock_bootstrap() -> None:
    respx.get(BOOTSTRAP).mock(
        return_value=httpx.Response(200, json=load("rdap_bootstrap_dns.json"))
    )


@respx.mock
async def test_registration_findings(
    config_for: Callable[[str], CollectorConfig],
    http_client: httpx.AsyncClient,
    domain_target: Target,
) -> None:
    mock_bootstrap()
    respx.get(DOMAIN_URL).mock(return_value=httpx.Response(200, json=load("rdap_example_com.json")))
    c = collector(config_for, http_client)
    findings = c.validate_output(domain_target, await c.collect(domain_target))

    registration = next(f for f in findings if f.type is FindingType.DOMAIN_REGISTRATION)
    assert registration.metadata["registrar"] == "Example Registrar, Inc."
    assert registration.metadata["created"] == "1995-08-14T04:00:00Z"
    assert registration.metadata["expires"] == "2027-08-13T04:00:00Z"
    assert registration.metadata["registrant_redacted"] is True
    assert registration.source_url == DOMAIN_URL
    assert registration.evidence is not None
    assert "Example Registrar" in registration.evidence.content

    nameservers = [f for f in findings if f.type is FindingType.NS_RECORD]
    assert [f.normalized_value for f in nameservers] == ["ns1.example.net", "ns2.example.net"]
    assert nameservers[0].relation_hint is not None
    assert nameservers[0].relation_hint.relation is RelationType.NAME_SERVED_BY
    assert not [f for f in findings if f.type is FindingType.ORGANIZATION]  # redacted registrant


@respx.mock
async def test_unredacted_registrant_organization_only(
    config_for: Callable[[str], CollectorConfig],
    http_client: httpx.AsyncClient,
    investigation_id: UUID,
) -> None:
    target = Target(investigation_id=investigation_id, type=TargetType.DOMAIN, value="example.org")
    mock_bootstrap()
    respx.get("https://rdap.example.org/domain/example.org").mock(
        return_value=httpx.Response(200, json=load("rdap_example_org_registrant.json"))
    )
    findings = await collector(config_for, http_client).collect(target)
    (org,) = [f for f in findings if f.type is FindingType.ORGANIZATION]
    assert org.value == "Example Org Ltd"
    assert org.relation_hint is not None
    assert org.relation_hint.relation is RelationType.REGISTERED_BY
    assert "Alex Example" not in " ".join(f.value for f in findings)  # no personal name kept


@respx.mock
async def test_bootstrap_is_cached_per_process(
    config_for: Callable[[str], CollectorConfig],
    http_client: httpx.AsyncClient,
    domain_target: Target,
) -> None:
    bootstrap = respx.get(BOOTSTRAP).mock(
        return_value=httpx.Response(200, json=load("rdap_bootstrap_dns.json"))
    )
    respx.get(DOMAIN_URL).mock(return_value=httpx.Response(200, json=load("rdap_example_com.json")))
    c = collector(config_for, http_client)
    await c.collect(domain_target)
    await c.collect(domain_target)
    assert bootstrap.call_count == 1


@respx.mock
async def test_404_is_empty(
    config_for: Callable[[str], CollectorConfig],
    http_client: httpx.AsyncClient,
    domain_target: Target,
) -> None:
    mock_bootstrap()
    respx.get(DOMAIN_URL).mock(return_value=httpx.Response(404))
    assert await collector(config_for, http_client).collect(domain_target) == []


@respx.mock
async def test_unknown_tld_is_empty(
    config_for: Callable[[str], CollectorConfig],
    http_client: httpx.AsyncClient,
    investigation_id: UUID,
) -> None:
    mock_bootstrap()
    target = Target(investigation_id=investigation_id, type=TargetType.DOMAIN, value="example.xyz")
    assert await collector(config_for, http_client).collect(target) == []


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(429, headers={"Retry-After": "7"}), RateLimitedError),
        (httpx.Response(503), TransientCollectorError),
        (httpx.Response(200, text="<html>not json</html>"), PermanentCollectorError),
        (httpx.Response(200, json=["unexpected"]), PermanentCollectorError),
    ],
)
@respx.mock
async def test_errors_are_mapped(
    config_for: Callable[[str], CollectorConfig],
    http_client: httpx.AsyncClient,
    domain_target: Target,
    response: httpx.Response,
    error: type[Exception],
) -> None:
    mock_bootstrap()
    respx.get(DOMAIN_URL).mock(return_value=response)
    with pytest.raises(error) as info:
        await collector(config_for, http_client).collect(domain_target)
    if isinstance(info.value, RateLimitedError):
        assert info.value.retry_after == 7
