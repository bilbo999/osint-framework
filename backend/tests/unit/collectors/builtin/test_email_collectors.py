"""email_basics, gravatar and hibp_breaches (no network: fakes, respx and the HIBP mock)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import date

import httpx
import pytest
import respx
from pydantic import SecretStr

from app.collectors.adapters.hibp import HibpBreach, HttpHibpClient, MockHibpClient
from app.collectors.base import CollectorDependencies
from app.collectors.builtin.email_basics import EmailBasicsCollector
from app.collectors.builtin.gravatar import DEFAULT_API_URL, GravatarCollector
from app.collectors.builtin.hibp_breaches import HibpBreachesCollector
from app.collectors.errors import (
    MissingApiKeyError,
    PermanentCollectorError,
    RateLimitedError,
    TransientCollectorError,
)
from app.core.config import CollectorConfig
from app.domain import FindingType, ProvenanceKind, RelationType, TargetType
from tests.conftest import FIXED_NOW
from tests.fixtures.fake_dns import FakeResolver
from tests.unit.collectors.builtin.conftest import MakeTarget, build

Config = Callable[[str], CollectorConfig]
EMAIL = "alex.example@example.org"


# --------------------------------------------------------------------------- email_basics
async def test_email_basics(config_for: Config, make_target: MakeTarget) -> None:
    target = make_target(TargetType.EMAIL, "Alex.Example@Example.ORG")
    resolver = FakeResolver({("example.org", "MX"): ["10 mx1.example.org.", "20 mx2.example.org."]})
    c = build(EmailBasicsCollector, config_for("email_basics"), dns_resolver=resolver)
    findings = c.validate_output(target, await c.collect(target))
    validation, domain, *mx = findings
    assert validation.type is FindingType.EMAIL_VALIDATION
    assert validation.value == "valid"
    assert validation.provenance_kind is ProvenanceKind.DERIVED
    assert validation.metadata["normalized_email"] == EMAIL
    assert domain.type is FindingType.DOMAIN
    assert domain.value == "example.org"
    assert domain.derived_from == [validation.id]
    assert [f.normalized_value for f in mx] == ["mx1.example.org", "mx2.example.org"]
    assert mx[0].provenance_kind is ProvenanceKind.OBSERVED
    assert mx[0].source == "dns"
    assert mx[0].relation_hint is not None
    assert mx[0].relation_hint.relation is RelationType.MAIL_HANDLED_BY


async def test_email_basics_without_mx_and_invalid(
    config_for: Config, make_target: MakeTarget
) -> None:
    c = build(EmailBasicsCollector, config_for("email_basics"), dns_resolver=FakeResolver())
    target = make_target(TargetType.EMAIL, EMAIL)
    findings = await c.collect(target)
    assert [f.type for f in findings] == [FindingType.EMAIL_VALIDATION, FindingType.DOMAIN]
    # A syntactically broken address cannot be built as a Target, so exercise the collector directly.
    bad = target.model_copy(update={"value": "not-an-email"})
    (only,) = c.validate_output(bad, await c.collect(bad))
    assert only.value == "invalid"
    assert only.metadata["syntax_valid"] is False


async def test_email_basics_dns_timeout(config_for: Config, make_target: MakeTarget) -> None:
    resolver = FakeResolver({("example.org", "MX"): TransientCollectorError("t")})
    c = build(EmailBasicsCollector, config_for("email_basics"), dns_resolver=resolver)
    with pytest.raises(TransientCollectorError):
        await c.collect(make_target(TargetType.EMAIL, EMAIL))


# ------------------------------------------------------------------------------- gravatar
DIGEST = hashlib.sha256(EMAIL.encode()).hexdigest()


@respx.mock
async def test_gravatar_uses_sha256_and_minimizes(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    route = respx.get(f"{DEFAULT_API_URL}/{DIGEST}").mock(
        return_value=httpx.Response(
            200,
            json={
                "hash": DIGEST,
                "profile_url": f"https://gravatar.com/{DIGEST}",
                "avatar_url": f"https://0.gravatar.com/avatar/{DIGEST}",
                "display_name": "Alex Example",
                "location": "Nowhere",
            },
        )
    )
    target = make_target(TargetType.EMAIL, "Alex.Example@Example.ORG ")
    c = build(GravatarCollector, config_for("gravatar"), http_client=http_client)
    (finding,) = c.validate_output(target, await c.collect(target))
    assert route.called
    assert EMAIL not in str(route.calls.last.request.url)  # only the hash is sent
    assert finding.value == DIGEST
    assert finding.metadata["hash_algorithm"] == "sha256"
    assert "display_name" not in finding.metadata
    assert finding.evidence is not None
    assert "Alex Example" not in finding.evidence.content

    config = config_for("gravatar").model_copy(update={"options": {"include_profile_fields": True}})
    (full,) = await build(GravatarCollector, config, http_client=http_client).collect(target)
    assert full.metadata["display_name"] == "Alex Example"


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(404), None),
        (httpx.Response(429, headers={"Retry-After": "2"}), RateLimitedError),
        (httpx.Response(503), TransientCollectorError),
        (httpx.Response(200, text="<html>"), PermanentCollectorError),
    ],
)
@respx.mock
async def test_gravatar_not_found_and_errors(
    config_for: Config,
    http_client: httpx.AsyncClient,
    make_target: MakeTarget,
    response: httpx.Response,
    error: type[Exception] | None,
) -> None:
    respx.get(f"{DEFAULT_API_URL}/{DIGEST}").mock(return_value=response)
    c = build(GravatarCollector, config_for("gravatar"), http_client=http_client)
    target = make_target(TargetType.EMAIL, EMAIL)
    if error is None:
        assert await c.collect(target) == []
    else:
        with pytest.raises(error):
            await c.collect(target)


# --------------------------------------------------------------------------- hibp_breaches
def test_hibp_metadata() -> None:
    meta = HibpBreachesCollector.metadata()
    assert meta.requires_api_key is True
    assert meta.api_key_env == "OSINT_HIBP_API_KEY"
    assert meta.source.requires_api_key is True


async def test_hibp_with_mock_client(config_for: Config, make_target: MakeTarget) -> None:
    c = HibpBreachesCollector(
        config_for("hibp_breaches"),
        CollectorDependencies(clock=lambda: FIXED_NOW),
        MockHibpClient(),
    )
    target = make_target(TargetType.EMAIL, EMAIL)
    older, newer = c.validate_output(target, await c.collect(target))
    assert (older.value, newer.value) == ("ExampleForum", "SampleShop")  # by breach date
    assert older.metadata["older_than_5_years"] is True  # 2016 vs. clock 2026-01-15
    assert newer.metadata["older_than_5_years"] is False
    assert older.metadata["data_classes"] == ["Email addresses", "Usernames"]
    assert older.evidence is not None
    assert older.evidence.request_summary == "HIBP breachedaccount lookup"
    assert EMAIL not in older.evidence.content
    assert await c.collect(make_target(TargetType.EMAIL, "nobody@example.org")) == []


HIBP_URL = "https://haveibeenpwned.com/api/v3/breachedaccount/alex.example%40example.org"
API_KEY = "test-key-not-a-real-secret"
PAYLOAD = [
    {
        "Name": "ExampleForum",
        "Title": "Example Forum",
        "Domain": "forum.example.com",
        "BreachDate": "2016-05-18",
        "DataClasses": ["Email addresses", "Passwords"],
        "IsVerified": True,
    }
]


@respx.mock
async def test_hibp_sends_key_header_and_never_stores_it(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    route = respx.get(HIBP_URL).mock(return_value=httpx.Response(200, json=PAYLOAD))
    deps = CollectorDependencies(
        http_client=http_client, api_key=SecretStr(API_KEY), clock=lambda: FIXED_NOW
    )
    c = HibpBreachesCollector(config_for("hibp_breaches"), deps)
    target = make_target(TargetType.EMAIL, EMAIL)
    findings = c.validate_output(target, await c.collect(target))

    request = route.calls.last.request
    assert request.headers["hibp-api-key"] == API_KEY
    assert request.url.params["truncateResponse"] == "false"
    dumped = " ".join(
        [f.model_dump_json() for f in findings]
        + [f.evidence.content for f in findings if f.evidence]
    )
    assert API_KEY not in dumped
    assert EMAIL not in dumped  # neither the address nor the URL ends up in findings/evidence
    assert findings[0].metadata["data_classes"] == [
        "Email addresses",
        "Passwords",
    ]  # class names only


async def test_hibp_without_key_or_client_is_missing_key(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    c = build(HibpBreachesCollector, config_for("hibp_breaches"), http_client=http_client)
    with pytest.raises(MissingApiKeyError):
        await c.collect(make_target(TargetType.EMAIL, EMAIL))


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(404), None),
        (httpx.Response(401), PermanentCollectorError),
        (httpx.Response(429, headers={"Retry-After": "9"}), RateLimitedError),
        (httpx.Response(502), TransientCollectorError),
        (httpx.Response(200, json=[{"unexpected": True}]), PermanentCollectorError),
        (httpx.Response(200, text="nope"), PermanentCollectorError),
    ],
)
@respx.mock
async def test_hibp_http_client_errors(
    http_client: httpx.AsyncClient, response: httpx.Response, error: type[Exception] | None
) -> None:
    respx.get(HIBP_URL).mock(return_value=response)
    client = HttpHibpClient(http_client, SecretStr(API_KEY))
    if error is None:
        assert await client.breached_account(EMAIL) == []
    else:
        with pytest.raises(error):
            await client.breached_account(EMAIL)


async def test_hibp_breach_model() -> None:
    breach = HibpBreach(
        name="X", title="X", breach_date=date(2020, 1, 1), data_classes=[], is_verified=False
    )
    assert breach.domain is None
