"""url_analysis, http_technologies, phone_basics and seed_pivot."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
import respx

from app.collectors.base import Collector
from app.collectors.builtin.http_technologies import HttpTechnologiesCollector
from app.collectors.builtin.phone_basics import PhoneBasicsCollector
from app.collectors.builtin.seed_pivot import SeedPivotCollector
from app.collectors.builtin.url_analysis import UrlAnalysisCollector
from app.collectors.errors import (
    PermanentCollectorError,
    RateLimitedError,
    TransientCollectorError,
)
from app.core.config import AppConfig, CollectorConfig
from app.domain import (
    FindingType,
    ProvenanceKind,
    RelationType,
    TargetSeeds,
    TargetType,
)
from tests.fixtures.fake_dns import FakeResolver
from tests.fixtures.fake_guard import AllowAnyGuard
from tests.unit.collectors.builtin.conftest import MakeTarget, build

Config = Callable[[str], CollectorConfig]


# ------------------------------------------------------------------------- url_analysis
async def test_url_analysis_decomposes_without_network_for_tld(
    config_for: Config, make_target: MakeTarget
) -> None:
    target = make_target(TargetType.URL, "https://a.b.example.co.uk:443/x")
    resolver = FakeResolver({("a.b.example.co.uk", "A"): ["192.0.2.7"]})
    c = build(UrlAnalysisCollector, config_for("url_analysis"), dns_resolver=resolver)
    findings = c.validate_output(target, await c.collect(target))
    by_type = {f.type: f for f in findings}

    url = by_type[FindingType.URL]
    assert url.normalized_value == "https://a.b.example.co.uk/x"
    assert [s.operation for s in url.normalization_steps] == ["remove_default_port"]
    assert by_type[FindingType.DOMAIN].value == "example.co.uk"
    assert by_type[FindingType.SUBDOMAIN].value == "a.b.example.co.uk"
    assert by_type[FindingType.TLD].value == "co.uk"
    for derived in ("domain", "subdomain", "tld"):
        finding = by_type[FindingType(derived)]
        assert finding.provenance_kind is ProvenanceKind.DERIVED
        assert finding.derived_from == [url.id]
    ip = by_type[FindingType.IP_ADDRESS]
    assert ip.provenance_kind is ProvenanceKind.OBSERVED
    assert ip.source == "dns"
    assert ip.relation_hint is not None
    assert ip.relation_hint.relation is RelationType.RESOLVES_TO


async def test_url_analysis_apex_and_ip_host(config_for: Config, make_target: MakeTarget) -> None:
    c = build(UrlAnalysisCollector, config_for("url_analysis"), dns_resolver=FakeResolver())
    apex = await c.collect(make_target(TargetType.URL, "https://example.com/"))
    assert {f.type for f in apex} == {FindingType.URL, FindingType.DOMAIN, FindingType.TLD}
    literal = make_target(TargetType.URL, "http://192.0.2.9:80/")
    findings = c.validate_output(literal, await c.collect(literal))
    assert [f.type for f in findings] == [FindingType.URL, FindingType.IP_ADDRESS]
    assert findings[1].provenance_kind is ProvenanceKind.DERIVED
    assert findings[1].is_user_seed  # the host the user typed is an echo, not a discovery
    assert not any(f.is_user_seed for f in apex)


async def test_url_analysis_dns_timeout(config_for: Config, make_target: MakeTarget) -> None:
    resolver = FakeResolver({("example.com", "A"): TransientCollectorError("t")})
    c = build(UrlAnalysisCollector, config_for("url_analysis"), dns_resolver=resolver)
    with pytest.raises(TransientCollectorError):
        await c.collect(make_target(TargetType.URL, "https://example.com/"))


# ------------------------------------------------------------------------ http_technologies
PAGE = (
    '<html><head><meta name="generator" content="ExampleCMS 4.2">'
    "<title>x</title></head><body>hello</body></html>"
)
URL = "https://example.com/"


def tech(config_for: Config, client: httpx.AsyncClient) -> HttpTechnologiesCollector:
    # The guard is exercised in test_http_technologies_guard.py; here the URLs are the fixtures'.
    return build(
        HttpTechnologiesCollector,
        config_for("http_technologies"),
        http_client=client,
        network_guard=AllowAnyGuard(),
    )


def test_http_technologies_is_off_by_default(app_config: AppConfig) -> None:
    enabled = {c.name for c in _build_enabled(app_config)}
    assert "http_technologies" not in enabled
    assert "geoip_maxmind" not in enabled


def _build_enabled(app_config: AppConfig) -> list[Collector]:
    from app.collectors import create_registry
    from app.core.settings import REPO_ROOT

    return create_registry(app_config.collectors, REPO_ROOT).build_enabled(app_config.collectors)


@respx.mock
async def test_http_technologies_single_get_and_only_declared_hints(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    route = respx.get(URL).mock(
        return_value=httpx.Response(
            200,
            text=PAGE,
            headers={
                "Server": "nginx/1.25.3",
                "X-Powered-By": "PHP/8.3",
                "Set-Cookie": "session=abc",
                "Authorization": "secret",
            },
        )
    )
    target = make_target(TargetType.URL, URL)
    c = tech(config_for, http_client)
    findings = c.validate_output(target, await c.collect(target))
    assert route.call_count == 1
    assert {f.value for f in findings} == {"nginx/1.25.3", "PHP/8.3", "ExampleCMS 4.2"}
    assert {f.metadata["declared_by"] for f in findings} == {"server", "x_powered_by", "generator"}
    evidence = findings[0].evidence
    assert evidence is not None
    assert "session=abc" not in evidence.content
    assert "secret" not in evidence.content


@respx.mock
async def test_http_technologies_redirect_limit_and_nothing_declared(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    target = make_target(TargetType.URL, URL)
    respx.get(URL).mock(
        return_value=httpx.Response(302, headers={"Location": "https://example.com/"})
    )
    with pytest.raises(PermanentCollectorError, match="redirects"):
        await tech(config_for, http_client).collect(target)

    respx.get(URL).mock(return_value=httpx.Response(200, text="<html></html>"))
    assert await tech(config_for, http_client).collect(target) == []

    respx.get(URL).mock(
        return_value=httpx.Response(302, headers={"Location": "ftp://example.com/x"})
    )
    with pytest.raises(PermanentCollectorError):
        await tech(config_for, http_client).collect(target)


@respx.mock
async def test_http_technologies_follows_up_to_three_redirects(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    respx.get("https://example.com/").mock(
        return_value=httpx.Response(301, headers={"Location": "/a"})
    )
    respx.get("https://example.com/a").mock(
        return_value=httpx.Response(200, headers={"Server": "nginx"}, text="")
    )
    findings = await tech(config_for, http_client).collect(make_target(TargetType.URL, URL))
    assert [f.value for f in findings] == ["nginx"]


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(404), None),
        (httpx.Response(429, headers={"Retry-After": "1"}), RateLimitedError),
        (httpx.Response(503), TransientCollectorError),
    ],
)
@respx.mock
async def test_http_technologies_errors(
    config_for: Config,
    http_client: httpx.AsyncClient,
    make_target: MakeTarget,
    response: httpx.Response,
    error: type[Exception] | None,
) -> None:
    respx.get(URL).mock(return_value=response)
    target = make_target(TargetType.URL, URL)
    if error is None:
        assert await tech(config_for, http_client).collect(target) == []
    else:
        with pytest.raises(error):
            await tech(config_for, http_client).collect(target)


# ------------------------------------------------------------------------- phone_basics
async def test_phone_possible_but_not_valid_reserved_range(
    config_for: Config, make_target: MakeTarget
) -> None:
    target = make_target(TargetType.PHONE, "+1 555 0100 123")
    c = build(PhoneBasicsCollector, config_for("phone_basics"))
    phone, meta = c.validate_output(target, await c.collect(target))
    assert phone.type is FindingType.PHONE
    assert phone.normalized_value == "+15550100123"
    assert [s.operation for s in phone.normalization_steps] == ["e164"]
    assert phone.provenance_kind is ProvenanceKind.DERIVED
    assert phone.is_user_seed  # the typed number is an echo of the input: it never scores
    assert meta.type is FindingType.PHONE_METADATA
    assert meta.metadata["region"] == "US"
    assert meta.metadata["country_code"] == 1
    assert meta.metadata["valid"] is False  # reserved fictional range: possible, not assigned
    assert meta.derived_from == [phone.id]


async def test_phone_valid_number_has_type(config_for: Config, make_target: MakeTarget) -> None:
    target = make_target(TargetType.PHONE, "+34 612 34 56 78")
    c = build(PhoneBasicsCollector, config_for("phone_basics"))
    phone, meta = await c.collect(target)
    assert phone.normalized_value == "+34612345678"
    assert meta.metadata["valid"] is True
    assert meta.metadata["region"] == "ES"
    assert meta.metadata["number_type"] == "mobile"


async def test_phone_invalid_emits_only_metadata(
    config_for: Config, make_target: MakeTarget
) -> None:
    target = make_target(TargetType.PHONE, "+1 555 01")
    c = build(PhoneBasicsCollector, config_for("phone_basics"))
    (meta,) = c.validate_output(target, await c.collect(target))
    assert meta.type is FindingType.PHONE_METADATA
    assert meta.metadata["valid"] is False
    assert not [f for f in await c.collect(target) if f.type is FindingType.PHONE]


async def test_phone_without_plus_uses_default_region(
    config_for: Config, make_target: MakeTarget
) -> None:
    config = config_for("phone_basics").model_copy(update={"options": {"default_region": "ES"}})
    c = build(PhoneBasicsCollector, config)
    phone, _ = await c.collect(make_target(TargetType.PHONE, "612 34 56 78"))
    assert phone.normalized_value == "+34612345678"


# --------------------------------------------------------------------------- seed_pivot
async def test_seed_pivot_marks_user_origin(config_for: Config, make_target: MakeTarget) -> None:
    seeds = TargetSeeds(
        first_name="Alex",
        last_name="Example",
        usernames=["Alex-Example"],
        emails=["Alex.Example@Example.org"],
        phones=["+1 555 0100 123"],
        related_domains=["Example.COM"],
    )
    target = make_target(TargetType.PERSON, "Alex Example", seeds)
    c = build(SeedPivotCollector, config_for("seed_pivot"))
    findings = c.validate_output(target, await c.collect(target))
    by_type = {f.type: f for f in findings}
    assert set(by_type) == {
        FindingType.PERSON_NAME,
        FindingType.USERNAME,
        FindingType.EMAIL,
        FindingType.PHONE,
        FindingType.DOMAIN,
    }
    assert by_type[FindingType.USERNAME].normalized_value == "alex-example"
    assert by_type[FindingType.EMAIL].normalized_value == "alex.example@example.org"
    assert by_type[FindingType.DOMAIN].normalized_value == "example.com"
    for finding in findings:
        assert finding.metadata["origin"] == "user_seed"
        assert finding.provenance_kind is ProvenanceKind.DERIVED
        assert finding.evidence is not None
        assert finding.evidence.kind.value == "computed"
    email_hint = by_type[FindingType.EMAIL].relation_hint
    assert email_hint is not None
    assert email_hint.relation is RelationType.HAS_EMAIL


async def test_seed_pivot_without_seeds_and_organizations(
    config_for: Config, make_target: MakeTarget
) -> None:
    c = build(SeedPivotCollector, config_for("seed_pivot"))
    assert await c.collect(make_target(TargetType.PERSON, "Alex Example")) == []
    org = make_target(
        TargetType.ORGANIZATION, "Example Org", TargetSeeds(related_domains=["example.org"])
    )
    (finding,) = await c.collect(org)
    assert finding.type is FindingType.DOMAIN
    assert finding.relation_hint is not None
    assert finding.relation_hint.subject_value == "Example Org"


# ------------------------------------------------------------- echo types (ADR-029 (3))
async def test_every_declared_echo_is_marked_as_the_users_own_input(
    config_for: Config, make_target: MakeTarget
) -> None:
    """A type declared in `echo_types` must never reach the score: every finding of that type the
    collector emits restates the input (`origin == user_seed`)."""
    seeds = TargetSeeds(
        first_name="Alex",
        last_name="Example",
        usernames=["alex"],
        emails=["alex@example.org"],
        phones=["+1 555 0100 123"],
        related_domains=["example.com"],
    )
    cases: list[tuple[Collector, list[tuple[TargetType, str, TargetSeeds | None]]]] = [
        (
            build(SeedPivotCollector, config_for("seed_pivot")),
            [(TargetType.PERSON, "Alex Example", seeds), (TargetType.ORGANIZATION, "Ex", seeds)],
        ),
        (
            build(PhoneBasicsCollector, config_for("phone_basics")),
            [(TargetType.PHONE, "+1 555 0100 123", None), (TargetType.PHONE, "+1 555 01", None)],
        ),
        (
            build(
                UrlAnalysisCollector,
                config_for("url_analysis"),
                dns_resolver=FakeResolver({("www.example.com", "A"): ["192.0.2.7"]}),
            ),
            [
                (TargetType.URL, "http://192.0.2.9/", None),
                (TargetType.URL, "https://www.example.com/", None),
            ],
        ),
    ]
    for collector, targets in cases:
        echoes = collector.metadata().echo_types
        for target_type, value, target_seeds in targets:
            target = make_target(target_type, value, target_seeds)
            for finding in collector.validate_output(target, await collector.collect(target)):
                if finding.type in echoes:
                    assert finding.is_user_seed, (collector.name, finding.type)
    # url_analysis declares none: the IPs of a host name are resolved, i.e. discovered.
    assert UrlAnalysisCollector.metadata().echo_types == frozenset()
