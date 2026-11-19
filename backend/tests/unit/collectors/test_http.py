"""Shared HTTP client (generic User-Agent, size cap) and status/error mapping. Uses respx."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest
import respx

from app.collectors.errors import (
    CollectorTimeoutError,
    PermanentCollectorError,
    RateLimitedError,
    TransientCollectorError,
)
from app.collectors.http import build_http_client, mapped_http_errors, raise_for_status_mapped
from app.core.config import AppConfig, HttpSection

URL = "https://api.example.com/v1/thing"


@pytest.fixture
def http_section(app_config: AppConfig) -> HttpSection:
    return app_config.settings.http


@pytest.fixture
async def client(http_section: HttpSection) -> AsyncIterator[httpx.AsyncClient]:
    async with build_http_client(http_section, timeout_seconds=5) as c:
        yield c


async def test_sends_the_generic_user_agent_from_settings(
    client: httpx.AsyncClient, http_section: HttpSection
) -> None:
    with respx.mock:
        route = respx.get(URL).respond(200, json={"ok": True})
        response = await client.get(URL)

    assert response.json() == {"ok": True}
    user_agent = route.calls.last.request.headers["user-agent"]
    assert user_agent == http_section.user_agent
    assert "@" not in user_agent  # no contact data
    assert "http" not in user_agent


async def test_2xx_and_404_are_not_errors(client: httpx.AsyncClient) -> None:
    with respx.mock:
        respx.get(URL).respond(200, json={})
        respx.get(URL + "/missing").respond(404)
        ok = await client.get(URL)
        missing = await client.get(URL + "/missing")

    raise_for_status_mapped(ok)
    raise_for_status_mapped(missing)  # "not found" is the collector's call


async def test_429_maps_to_rate_limited_with_retry_after(client: httpx.AsyncClient) -> None:
    with respx.mock:
        respx.get(URL).respond(429, headers={"Retry-After": "7"})
        response = await client.get(URL)

    with pytest.raises(RateLimitedError) as exc:
        raise_for_status_mapped(response)
    assert exc.value.retry_after == 7


async def test_429_without_retry_after(client: httpx.AsyncClient) -> None:
    with respx.mock:
        respx.get(URL).respond(429)
        response = await client.get(URL)

    with pytest.raises(RateLimitedError) as exc:
        raise_for_status_mapped(response)
    assert exc.value.retry_after is None


async def test_429_with_http_date_retry_after(client: httpx.AsyncClient) -> None:
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    with respx.mock:
        respx.get(URL).respond(429, headers={"Retry-After": when})
        response = await client.get(URL)

    with pytest.raises(RateLimitedError) as exc:
        raise_for_status_mapped(response)
    assert exc.value.retry_after is not None
    assert 25 <= exc.value.retry_after <= 30


async def test_429_with_garbage_retry_after(client: httpx.AsyncClient) -> None:
    with respx.mock:
        respx.get(URL).respond(429, headers={"Retry-After": "soon"})
        response = await client.get(URL)

    with pytest.raises(RateLimitedError) as exc:
        raise_for_status_mapped(response)
    assert exc.value.retry_after is None


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_5xx_is_transient(client: httpx.AsyncClient, status: int) -> None:
    with respx.mock:
        respx.get(URL).respond(status)
        response = await client.get(URL)

    with pytest.raises(TransientCollectorError) as exc:
        raise_for_status_mapped(response)
    assert not isinstance(exc.value, RateLimitedError)


@pytest.mark.parametrize("status", [400, 401, 403, 410, 422])
async def test_other_4xx_is_permanent(client: httpx.AsyncClient, status: int) -> None:
    with respx.mock:
        respx.get(URL).respond(status)
        response = await client.get(URL)

    with pytest.raises(PermanentCollectorError):
        raise_for_status_mapped(response)


async def test_503_then_200_sequence(client: httpx.AsyncClient) -> None:
    with respx.mock:
        respx.get(URL).mock(side_effect=[httpx.Response(503), httpx.Response(200, text="fine")])
        first = await client.get(URL)
        second = await client.get(URL)

    with pytest.raises(TransientCollectorError):
        raise_for_status_mapped(first)
    raise_for_status_mapped(second)
    assert second.text == "fine"


async def test_transport_errors_are_mapped(client: httpx.AsyncClient) -> None:
    with respx.mock:
        respx.get(URL + "/slow").mock(side_effect=httpx.ConnectTimeout("t"))
        respx.get(URL + "/down").mock(side_effect=httpx.ConnectError("secret-host.internal"))

        with pytest.raises(CollectorTimeoutError), mapped_http_errors():
            await client.get(URL + "/slow")
        with pytest.raises(TransientCollectorError) as exc, mapped_http_errors():
            await client.get(URL + "/down")

    assert "secret-host" not in str(exc.value)  # only the exception type is kept


def test_mapped_http_errors_lets_other_exceptions_through() -> None:
    with pytest.raises(ValueError, match="bug"), mapped_http_errors():
        raise ValueError("bug")


async def test_oversized_response_is_rejected(http_section: HttpSection) -> None:
    small = http_section.model_copy(update={"max_response_bytes": 10})
    async with build_http_client(small, timeout_seconds=5) as client:
        with respx.mock:
            respx.get(URL).respond(200, content=b"x" * 11)
            with pytest.raises(PermanentCollectorError, match="too large"):
                await client.get(URL)
            respx.get(URL + "/ok").respond(200, content=b"x" * 10)
            assert (await client.get(URL + "/ok")).content == b"x" * 10


async def test_oversized_response_without_content_length_is_rejected(
    http_section: HttpSection,
) -> None:
    small = http_section.model_copy(update={"max_response_bytes": 10})

    async def chunks() -> AsyncIterator[bytes]:
        yield b"x" * 8
        yield b"y" * 8

    async with build_http_client(small, timeout_seconds=5) as client:
        with respx.mock:
            respx.get(URL).mock(return_value=httpx.Response(200, content=chunks()))
            with pytest.raises(PermanentCollectorError, match="too large"):
                await client.get(URL)


async def test_redirects_are_followed(client: httpx.AsyncClient) -> None:
    with respx.mock:
        respx.get(URL).respond(302, headers={"Location": URL + "/final"})
        respx.get(URL + "/final").respond(200, text="landed")
        response = await client.get(URL)
    assert response.text == "landed"


async def test_client_uses_configured_tls_and_timeouts(http_section: HttpSection) -> None:
    async with build_http_client(http_section, timeout_seconds=12) as client:
        assert client.timeout.read == 12
        assert client.timeout.connect == http_section.connect_timeout_seconds
        assert client.follow_redirects
