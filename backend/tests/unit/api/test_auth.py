"""Login, sessions (idle + absolute expiry), logout and personal tokens."""

from __future__ import annotations

from httpx import Response

from app.core.security import hash_password, hash_token, verify_password
from app.domain.enums import Role
from tests.unit.api.conftest import CSRF_HEADER, PASSWORD, Api

LOGIN = "/api/v1/auth/login"
ME = "/api/v1/auth/me"


async def test_login_sets_a_hardened_cookie_and_returns_the_csrf_token(api: Api) -> None:
    user = await api.create_user(Role.ANALYST)
    client = api.client()

    response = await client.post(LOGIN, json={"email": user.email, "password": PASSWORD})

    assert response.status_code == 200
    body = response.json()
    assert body["user"]["email"] == user.email
    assert body["user"]["role"] == "analyst"
    assert "password" not in str(body)
    cookies = {h.split("=", 1)[0]: h for h in response.headers.get_list("set-cookie")}
    session = cookies["osint_session"]
    assert "HttpOnly" in session
    assert "Secure" in session
    assert "SameSite=strict" in session
    assert "Max-Age=86400" in session  # absolute timeout: 24 h
    # The CSRF cookie must be readable by the UI, so it is not HttpOnly.
    assert "HttpOnly" not in cookies["osint_session_csrf"]
    assert body["csrf_token"] in cookies["osint_session_csrf"]


async def test_wrong_password_and_unknown_user_are_indistinguishable(api: Api) -> None:
    user = await api.create_user()
    client = api.client()

    wrong = await client.post(LOGIN, json={"email": user.email, "password": "not the password"})
    unknown = await client.post(
        LOGIN, json={"email": "nobody@example.com", "password": "not the password"}
    )

    assert wrong.status_code == unknown.status_code == 401
    assert wrong.headers["content-type"].startswith("application/problem+json")

    def comparable(response: Response) -> dict[str, object]:
        return {k: v for k, v in response.json().items() if k != "request_id"}

    assert comparable(wrong) == comparable(unknown)
    assert "set-cookie" not in wrong.headers


async def test_disabled_users_cannot_log_in(api: Api) -> None:
    user = await api.create_user()
    async with api.uow_factory() as uow:
        await uow.users.set_active(user.id, False)
        await uow.commit()

    response = await api.client().post(LOGIN, json={"email": user.email, "password": PASSWORD})

    assert response.status_code == 401


async def test_email_is_case_insensitive(api: Api) -> None:
    user = await api.create_user(email="mixed@example.com")
    response = await api.client().post(
        LOGIN, json={"email": " MIXED@Example.com ", "password": PASSWORD}
    )
    assert response.status_code == 200
    assert response.json()["user"]["id"] == str(user.id)


async def test_me_requires_authentication(api: Api) -> None:
    response = await api.client().get(ME)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_me_returns_the_logged_in_user(api: Api) -> None:
    user = await api.create_user(Role.VIEWER)
    client = await api.login(user)
    response = await client.get(ME)
    assert response.status_code == 200
    assert response.json()["id"] == str(user.id)
    assert "password_hash" not in response.text


async def test_logout_invalidates_the_session(api: Api) -> None:
    client = await api.as_role()
    stolen_cookie = client.cookies["osint_session"]

    assert (await client.post("/api/v1/auth/logout")).status_code == 204

    replay = api.client(cookies={"osint_session": stolen_cookie})
    assert (await replay.get(ME)).status_code == 401


async def test_session_expires_after_inactivity(api: Api) -> None:
    client = await api.as_role()
    api.clock.advance(minutes=479)
    assert (await client.get(ME)).status_code == 200  # activity renews the idle window
    api.clock.advance(minutes=479)
    assert (await client.get(ME)).status_code == 200
    api.clock.advance(minutes=481)  # idle timeout is 480 minutes
    assert (await client.get(ME)).status_code == 401


async def test_session_expires_after_the_absolute_lifetime_even_if_active(api: Api) -> None:
    client = await api.as_role()
    for _ in range(3):  # three 7 h steps keep it active for 21 h
        api.clock.advance(hours=7)
        assert (await client.get(ME)).status_code == 200
    api.clock.advance(hours=4)  # 25 h since login: past the 24 h cap
    assert (await client.get(ME)).status_code == 401


async def test_expired_sessions_are_removed(api: Api) -> None:
    client = await api.as_role()
    api.clock.advance(hours=9)
    await client.get(ME)
    async with api.uow_factory() as uow:
        token = client.cookies["osint_session"]
        assert await uow.sessions.get_by_token_hash(hash_token(token)) is None


async def test_bearer_token_flow_and_revocation(api: Api) -> None:
    client = await api.as_role(Role.ANALYST)
    created = await client.post("/api/v1/auth/tokens", json={"name": "laptop"})
    assert created.status_code == 201
    token = created.json()["token"]
    assert token.startswith("osk_")

    cli = api.client(headers={"Authorization": f"Bearer {token}"})
    assert (await cli.get(ME)).status_code == 200
    listed = (await client.get("/api/v1/auth/tokens")).json()
    assert [t["name"] for t in listed] == ["laptop"]
    assert "token" not in listed[0]  # the plaintext is only shown on creation

    token_id = created.json()["id"]
    assert (await client.delete(f"/api/v1/auth/tokens/{token_id}")).status_code == 204
    assert (await cli.get(ME)).status_code == 401


async def test_expired_tokens_are_refused(api: Api) -> None:
    client = await api.as_role()
    created = await client.post("/api/v1/auth/tokens", json={"name": "short", "expires_in_days": 1})
    cli = api.client(headers={"Authorization": f"Bearer {created.json()['token']}"})
    assert (await cli.get(ME)).status_code == 200
    api.clock.advance(days=2)
    assert (await cli.get(ME)).status_code == 401


async def test_tokens_are_stored_hashed_and_a_token_cannot_mint_tokens(api: Api) -> None:
    client = await api.as_role()
    created = (await client.post("/api/v1/auth/tokens", json={"name": "x"})).json()
    async with api.uow_factory() as uow:
        record = await uow.api_tokens.get_by_token_hash(hash_token(created["token"]))
        assert record is not None
        assert created["token"] not in record.model_dump_json()
    cli = api.client(headers={"Authorization": f"Bearer {created['token']}"})
    assert (await cli.post("/api/v1/auth/tokens", json={"name": "child"})).status_code == 403


async def test_users_cannot_revoke_other_users_tokens(api: Api) -> None:
    alice = await api.as_role()
    mallory = await api.as_role()
    token_id = (await alice.post("/api/v1/auth/tokens", json={"name": "a"})).json()["id"]
    assert (await mallory.delete(f"/api/v1/auth/tokens/{token_id}")).status_code == 404


async def test_invalid_bearer_does_not_fall_back_to_the_cookie(api: Api) -> None:
    client = await api.as_role()
    response = await client.get(ME, headers={"Authorization": "Bearer osk_bogus"})
    assert response.status_code == 401


async def test_login_and_failures_are_audited_without_secrets(api: Api) -> None:
    user = await api.create_user()
    client = api.client()
    await client.post(LOGIN, json={"email": user.email, "password": "wrong password!!"})
    await client.post(LOGIN, json={"email": user.email, "password": PASSWORD})

    events = await api.audit()
    actions = [e.action for e in events]
    assert "auth.login_failed" in actions
    assert "auth.login_succeeded" in actions
    dump = " ".join(e.model_dump_json() for e in events)
    assert PASSWORD not in dump
    assert "wrong password" not in dump
    assert user.email not in dump  # only a digest of the typed email is kept


async def test_passwords_are_argon2id_and_never_stored_in_clear(api: Api) -> None:
    user = await api.create_user()
    assert user.password_hash.startswith("$argon2id$")
    assert PASSWORD not in user.password_hash
    assert verify_password(PASSWORD, user.password_hash)
    assert not verify_password("other", user.password_hash)
    assert not verify_password(PASSWORD, "not-a-hash")


def test_hashes_use_a_random_salt() -> None:
    assert hash_password("same password!!") != hash_password("same password!!")


async def test_csrf_header_name_comes_from_the_configuration(api: Api) -> None:
    assert api.config.settings.security.csrf_header_name == CSRF_HEADER
