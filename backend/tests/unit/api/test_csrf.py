"""CSRF: unsafe requests with a session cookie need the CSRF header; Bearer does not."""

from __future__ import annotations

from app.domain.enums import Role
from tests.unit.api.conftest import CSRF_HEADER, Api

INVESTIGATIONS = "/api/v1/investigations"


async def test_post_without_the_csrf_header_is_forbidden(api: Api) -> None:
    client = await api.as_role()
    del client.headers[CSRF_HEADER]

    response = await client.post(INVESTIGATIONS, json={"name": "case"})

    assert response.status_code == 403
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["type"] == "urn:osint:problem:csrf"
    assert CSRF_HEADER in response.json()["detail"]


async def test_post_with_cookie_and_header_succeeds(api: Api) -> None:
    client = await api.as_role()
    assert (await client.post(INVESTIGATIONS, json={"name": "case"})).status_code == 201


async def test_a_wrong_csrf_token_is_forbidden(api: Api) -> None:
    client = await api.as_role()
    client.headers[CSRF_HEADER] = "0" * 64
    assert (await client.post(INVESTIGATIONS, json={"name": "case"})).status_code == 403


async def test_the_csrf_token_of_another_session_is_forbidden(api: Api) -> None:
    mine = await api.as_role()
    theirs = await api.as_role()
    mine.headers[CSRF_HEADER] = theirs.headers[CSRF_HEADER]
    assert (await mine.post(INVESTIGATIONS, json={"name": "case"})).status_code == 403


async def test_every_unsafe_method_is_protected(api: Api) -> None:
    client = await api.as_role(Role.ADMIN)
    created = await client.post(INVESTIGATIONS, json={"name": "case"})
    path = f"{INVESTIGATIONS}/{created.json()['id']}"
    del client.headers[CSRF_HEADER]

    assert (await client.patch(path, json={"name": "new"})).status_code == 403
    assert (await client.delete(path)).status_code == 403
    assert (await client.put("/api/v1/collectors/keyed/api-key", json={})).status_code == 403
    assert (await client.get(path)).status_code == 200  # safe methods need no token


async def test_bearer_requests_do_not_need_csrf(api: Api) -> None:
    client = await api.as_role()
    token = (await client.post("/api/v1/auth/tokens", json={"name": "cli"})).json()["token"]
    cli = api.client(headers={"Authorization": f"Bearer {token}"})

    assert (await cli.post(INVESTIGATIONS, json={"name": "from cli"})).status_code == 201


async def test_login_is_exempt_but_logout_is_not(api: Api) -> None:
    user = await api.create_user()
    client = await api.login(user)  # login itself carried no CSRF header
    del client.headers[CSRF_HEADER]
    assert (await client.post("/api/v1/auth/logout")).status_code == 403
