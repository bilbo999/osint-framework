"""http_technologies against hostile input: destinations it must not reach (M2) and bodies it must
not read in full (B2)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from app.collectors.builtin.http_technologies import HttpTechnologiesCollector
from app.collectors.http import build_http_client
from app.collectors.netguard import NonPublicDestinationError, PublicNetworkGuard
from app.core.config import AppConfig, CollectorConfig
from app.domain import TargetType
from tests.fixtures.fake_dns import FakeResolver
from tests.fixtures.fake_guard import PUBLIC_TEST_IP, public_zone
from tests.unit.collectors.builtin.conftest import MakeTarget, build

Config = Callable[[str], CollectorConfig]
PAGE = '<html><head><meta name="generator" content="ExampleCMS 4.2"></head></html>'


class Recorder:
    """Transport handler that remembers every request that reached the network."""

    def __init__(self, responses: dict[str, httpx.Response] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._responses = responses or {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._responses.get(request.url.host, httpx.Response(200, text=PAGE))


def collector(
    config_for: Config, client: httpx.AsyncClient, resolver: FakeResolver
) -> HttpTechnologiesCollector:
    return build(
        HttpTechnologiesCollector,
        config_for("http_technologies"),
        http_client=client,
        network_guard=PublicNetworkGuard(resolver),
    )


# ------------------------------------------------------------------------------ M2: SSRF
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/api/v1/health",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/",
        "http://[::1]/",
    ],
)
async def test_a_url_pointing_inside_the_network_is_never_requested(
    config_for: Config, make_target: MakeTarget, url: str
) -> None:
    recorder = Recorder()
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        c = collector(config_for, client, FakeResolver())
        with pytest.raises(NonPublicDestinationError):
            await c.collect(make_target(TargetType.URL, url))
    assert recorder.requests == []


async def test_a_hostname_that_resolves_to_a_private_address_is_refused(
    config_for: Config, make_target: MakeTarget
) -> None:
    recorder = Recorder()
    resolver = FakeResolver({("intranet.example.com", "A"): ["10.1.2.3"]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        with pytest.raises(NonPublicDestinationError):
            await collector(config_for, client, resolver).collect(
                make_target(TargetType.URL, "https://intranet.example.com/")
            )
    assert recorder.requests == []


async def test_a_redirect_to_an_internal_address_is_refused_at_the_hop(
    config_for: Config, make_target: MakeTarget
) -> None:
    """The public page is fine; where it sends the client is checked all over again."""
    recorder = Recorder(
        {
            PUBLIC_TEST_IP: httpx.Response(
                302, headers={"Location": "http://169.254.169.254/latest/"}
            )
        }
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        c = collector(config_for, client, public_zone("example.com"))
        with pytest.raises(NonPublicDestinationError):
            await c.collect(make_target(TargetType.URL, "https://example.com/"))
    assert [r.url.host for r in recorder.requests] == [PUBLIC_TEST_IP]  # the second hop never left


async def test_a_redirect_to_a_hostname_that_resolves_inside_is_refused(
    config_for: Config, make_target: MakeTarget
) -> None:
    recorder = Recorder(
        {PUBLIC_TEST_IP: httpx.Response(301, headers={"Location": "https://evil.example.net/x"})}
    )
    resolver = FakeResolver(
        {("example.com", "A"): [PUBLIC_TEST_IP], ("evil.example.net", "A"): ["127.0.0.1"]}
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        with pytest.raises(NonPublicDestinationError):
            await collector(config_for, client, resolver).collect(
                make_target(TargetType.URL, "https://example.com/")
            )
    assert len(recorder.requests) == 1


async def test_a_public_url_works_and_is_requested_by_address_with_its_own_name(
    config_for: Config, make_target: MakeTarget
) -> None:
    recorder = Recorder(
        {PUBLIC_TEST_IP: httpx.Response(200, text=PAGE, headers={"Server": "nginx"})}
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(recorder)) as client:
        c = collector(config_for, client, public_zone("example.com"))
        target = make_target(TargetType.URL, "https://example.com/")
        findings = c.validate_output(target, await c.collect(target))

    (request,) = recorder.requests
    assert request.url.host == PUBLIC_TEST_IP
    assert request.headers["host"] == "example.com"
    assert {f.value for f in findings} == {"nginx", "ExampleCMS 4.2"}
    evidence = findings[0].evidence
    assert evidence is not None
    assert "example.com" in evidence.content  # the recorded URL is the one the user gave...
    assert PUBLIC_TEST_IP not in evidence.content  # ...not the address it was pinned to


# ------------------------------------------------------------------- B2: bounded reading
class Pages:
    """A body that would never end: counts what the client pulled from it."""

    def __init__(self, chunk: int = 1024, chunks: int = 100_000) -> None:
        self.chunk, self.chunks, self.sent = chunk, chunks, 0

    async def stream(self) -> AsyncIterator[bytes]:
        for _ in range(self.chunks):
            self.sent += 1
            yield b"x" * self.chunk


async def test_only_the_configured_prefix_of_a_huge_page_is_downloaded(
    app_config: AppConfig, config_for: Config, make_target: MakeTarget
) -> None:
    pages = Pages()  # 100 MB, no Content-Length: chunked
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"Server": "nginx"}, content=pages.stream())
    )
    async with build_http_client(
        app_config.settings.http, timeout_seconds=5, transport=transport
    ) as client:
        c = build(
            HttpTechnologiesCollector,
            config_for("http_technologies"),
            http_client=client,
            network_guard=PublicNetworkGuard(public_zone("example.com")),
        )
        findings = await c.collect(make_target(TargetType.URL, "https://example.com/"))

    assert [f.value for f in findings] == ["nginx"]
    assert pages.sent <= 64 + 1  # 64 KiB of 1 KiB chunks, never the 100 MB (nor the 5 MiB cap)


async def test_a_declared_huge_length_does_not_stop_the_prefix_read(
    app_config: AppConfig, config_for: Config, make_target: MakeTarget
) -> None:
    """The 5 MiB limit protects collectors that need the whole body, not one that wants 64 KiB."""
    big = str(50 * 1024 * 1024)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200, headers={"Server": "nginx", "Content-Length": big}, content=b"x" * 2048
        )
    )
    async with build_http_client(
        app_config.settings.http, timeout_seconds=5, transport=transport
    ) as client:
        c = build(
            HttpTechnologiesCollector,
            config_for("http_technologies"),
            http_client=client,
            network_guard=PublicNetworkGuard(public_zone("example.com")),
        )
        findings = await c.collect(make_target(TargetType.URL, "https://example.com/"))
    assert [f.value for f in findings] == ["nginx"]
