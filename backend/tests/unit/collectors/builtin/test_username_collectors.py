"""username_github and username_gitlab (respx only)."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
import respx
from pydantic import SecretStr

from app.collectors.base import CollectorDependencies
from app.collectors.builtin.username_github import API_URL as GITHUB_URL
from app.collectors.builtin.username_github import UsernameGithubCollector
from app.collectors.builtin.username_gitlab import API_URL as GITLAB_URL
from app.collectors.builtin.username_gitlab import UsernameGitlabCollector
from app.collectors.errors import (
    PermanentCollectorError,
    RateLimitedError,
    TransientCollectorError,
)
from app.core.config import CollectorConfig
from app.domain import FindingType, TargetType
from tests.conftest import FIXED_NOW
from tests.unit.collectors.builtin.conftest import MakeTarget, build

Config = Callable[[str], CollectorConfig]

GITHUB_USER = {
    "login": "alex-example",
    "html_url": "https://github.com/alex-example",
    "created_at": "2015-01-01T00:00:00Z",
    "public_repos": 3,
    "public_gists": 0,
    "followers": 5,
    "following": 1,
    "name": "Alex Example",
    "company": "Example Org",
    "location": "Nowhere",
    "blog": "https://example.org",
    "email": "alex.example@example.org",
    "bio": "private-ish text",
}


def github(config: CollectorConfig, client: httpx.AsyncClient, key: str | None = None):  # type: ignore[no-untyped-def]
    deps = CollectorDependencies(
        http_client=client, api_key=SecretStr(key) if key else None, clock=lambda: FIXED_NOW
    )
    return UsernameGithubCollector(config, deps)


@respx.mock
async def test_github_keeps_only_allowed_fields(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    route = respx.get(f"{GITHUB_URL}/alex-example").mock(
        return_value=httpx.Response(200, json=GITHUB_USER)
    )
    target = make_target(TargetType.USERNAME, "Alex-Example")
    c = github(config_for("username_github"), http_client)
    (finding,) = c.validate_output(target, await c.collect(target))
    assert "authorization" not in route.calls.last.request.headers  # no token configured
    assert finding.type is FindingType.ACCOUNT_PRESENCE
    assert finding.value == "github:alex-example"
    assert finding.metadata["profile_url"] == "https://github.com/alex-example"
    assert finding.metadata["followers"] == 5
    for forbidden in ("name", "company", "location", "blog", "email", "bio"):
        assert forbidden not in finding.metadata
    assert finding.evidence is not None
    assert "Alex Example" not in finding.evidence.content
    assert "alex.example@example.org" not in finding.evidence.content


@respx.mock
async def test_github_profile_fields_opt_in_and_token(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    route = respx.get(f"{GITHUB_URL}/alex-example").mock(
        return_value=httpx.Response(200, json=GITHUB_USER)
    )
    config = config_for("username_github").model_copy(
        update={"options": {"include_profile_fields": True}}
    )
    c = github(config, http_client, key="dummy-token")
    (finding,) = await c.collect(make_target(TargetType.USERNAME, "alex-example"))
    assert finding.metadata["location"] == "Nowhere"
    assert "email" not in finding.metadata
    assert route.calls.last.request.headers["authorization"] == "Bearer dummy-token"
    assert "dummy-token" not in finding.model_dump_json()
    assert finding.evidence is not None
    assert "dummy-token" not in finding.evidence.content


def test_github_token_is_optional() -> None:
    meta = UsernameGithubCollector.metadata()
    assert meta.requires_api_key is False
    assert meta.api_key_env == "OSINT_GITHUB_TOKEN"


@respx.mock
async def test_github_errors(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    c = github(config_for("username_github"), http_client)
    target = make_target(TargetType.USERNAME, "alex-example")
    url = f"{GITHUB_URL}/alex-example"
    respx.get(url).mock(return_value=httpx.Response(404))
    assert await c.collect(target) == []
    cases: list[tuple[httpx.Response, type[Exception]]] = [
        (httpx.Response(429, headers={"Retry-After": "5"}), RateLimitedError),
        (
            httpx.Response(
                403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "9999999999"}
            ),
            RateLimitedError,
        ),
        (httpx.Response(403), PermanentCollectorError),
        (httpx.Response(500), TransientCollectorError),
        (httpx.Response(200, text="<html>"), PermanentCollectorError),
        (httpx.Response(200, json={"message": "odd"}), PermanentCollectorError),
    ]
    for response, error in cases:
        respx.get(url).mock(return_value=response)
        with pytest.raises(error):
            await c.collect(target)


async def test_github_impossible_login_makes_no_request(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    c = github(config_for("username_github"), http_client)
    assert await c.collect(make_target(TargetType.USERNAME, "not_a.github")) == []


# ------------------------------------------------------------------------------- gitlab
GITLAB_USER = {
    "id": 7,
    "username": "alex-example",
    "name": "Alex Example",
    "state": "active",
    "web_url": "https://gitlab.com/alex-example",
    "avatar_url": "https://gitlab.com/uploads/avatar.png",
}


@respx.mock
async def test_gitlab_presence_and_minimization(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    route = respx.get(GITLAB_URL).mock(return_value=httpx.Response(200, json=[GITLAB_USER]))
    c = build(UsernameGitlabCollector, config_for("username_gitlab"), http_client=http_client)
    target = make_target(TargetType.USERNAME, "alex-example")
    (finding,) = c.validate_output(target, await c.collect(target))
    assert route.calls.last.request.url.params["username"] == "alex-example"
    assert finding.value == "gitlab:alex-example"
    assert finding.metadata["profile_url"] == "https://gitlab.com/alex-example"
    assert "name" not in finding.metadata
    assert finding.evidence is not None
    assert "Alex Example" not in finding.evidence.content
    assert "avatar" not in finding.evidence.content

    config = config_for("username_gitlab").model_copy(
        update={"options": {"include_profile_fields": True}}
    )
    (full,) = await build(UsernameGitlabCollector, config, http_client=http_client).collect(target)
    assert full.metadata["name"] == "Alex Example"


@respx.mock
async def test_gitlab_empty_list_means_not_found_and_errors(
    config_for: Config, http_client: httpx.AsyncClient, make_target: MakeTarget
) -> None:
    c = build(UsernameGitlabCollector, config_for("username_gitlab"), http_client=http_client)
    target = make_target(TargetType.USERNAME, "alex-example")
    respx.get(GITLAB_URL).mock(return_value=httpx.Response(200, json=[]))
    assert await c.collect(target) == []
    respx.get(GITLAB_URL).mock(
        return_value=httpx.Response(200, json=[{**GITLAB_USER, "username": "other"}])
    )
    assert await c.collect(target) == []  # fuzzy matches are not the same account
    for response, error in [
        (httpx.Response(429, headers={"Retry-After": "2"}), RateLimitedError),
        (httpx.Response(502), TransientCollectorError),
        (httpx.Response(200, json={"message": "x"}), PermanentCollectorError),
        (httpx.Response(200, text="<html>"), PermanentCollectorError),
    ]:
        respx.get(GITLAB_URL).mock(return_value=response)
        with pytest.raises(error):
            await c.collect(target)
