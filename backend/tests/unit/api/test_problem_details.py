"""Errors are RFC 9457 problem details, never stack traces."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.domain.enums import Role
from app.services.investigations import InvestigationService
from tests.unit.api.conftest import BASE_URL, Api

PROBLEM = "application/problem+json"


def assert_problem(response: object, status: int) -> dict[str, object]:
    from httpx import Response

    assert isinstance(response, Response)
    assert response.status_code == status
    assert response.headers["content-type"].startswith(PROBLEM)
    body: dict[str, object] = response.json()
    assert body["status"] == status
    assert isinstance(body["title"], str)
    assert body["instance"] == response.request.url.path
    assert body["request_id"] == response.headers["x-request-id"]
    return body


async def test_unknown_resource_is_a_404_problem(api: Api) -> None:
    client = await api.as_role()
    body = assert_problem(
        await client.get("/api/v1/investigations/00000000-0000-0000-0000-000000000001"), 404
    )
    assert body["type"] == "urn:osint:problem:not-found"


async def test_unknown_route_is_a_problem_too(api: Api) -> None:
    assert_problem(await api.client().get("/api/v1/nope"), 404)


async def test_validation_errors_list_the_offending_fields(api: Api) -> None:
    client = await api.as_role()
    body = assert_problem(await client.post("/api/v1/investigations", json={"name": ""}), 422)
    errors = body["errors"]
    assert isinstance(errors, list)
    assert errors[0]["loc"] == ["body", "name"]
    assert "input" not in errors[0]  # never echo what the client sent


async def test_malformed_json_and_bad_uuids_are_422(api: Api) -> None:
    client = await api.as_role()
    assert_problem(await client.get("/api/v1/investigations/not-a-uuid"), 422)
    assert_problem(
        await client.post(
            "/api/v1/investigations",
            content=b"{not json",
            headers={"Content-Type": "application/json"},
        ),
        422,
    )


async def test_permission_and_conflict_problems(api: Api) -> None:
    viewer = await api.as_role(Role.VIEWER)
    assert_problem(await viewer.post("/api/v1/investigations", json={"name": "x"}), 403)

    analyst = await api.as_role()
    created = (await analyst.post("/api/v1/investigations", json={"name": "x"})).json()
    await analyst.post(f"/api/v1/investigations/{created['id']}/close")
    body = assert_problem(
        await analyst.post(
            "/api/v1/targets",
            json={"investigation_id": created["id"], "type": "domain", "value": "example.com"},
        ),
        409,
    )
    assert body["type"] == "urn:osint:problem:investigation-closed"


async def test_unauthenticated_problem_does_not_say_why(api: Api) -> None:
    response = await api.client().get("/api/v1/investigations")
    body = assert_problem(response, 401)
    assert body["detail"] == "Invalid or missing credentials."


async def test_unexpected_errors_are_generic(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("secret internal detail: password=hunter2")

    monkeypatch.setattr(InvestigationService, "create", boom)
    client = await api.as_role()
    quiet = AsyncClient(
        transport=ASGITransport(app=api.app, raise_app_exceptions=False),
        base_url=BASE_URL,
        cookies=client.cookies,
        headers=dict(client.headers),
    )
    response = await quiet.post("/api/v1/investigations", json={"name": "x"})
    await quiet.aclose()

    body = assert_problem(response, 500)
    assert "hunter2" not in response.text
    assert "RuntimeError" not in response.text
    assert body.get("detail") is None


async def test_security_headers_and_request_id(api: Api) -> None:
    response = await api.client().get("/api/v1/health", headers={"X-Request-ID": "trace-12345678"})
    assert response.headers["x-request-id"] == "trace-12345678"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in response.headers["content-security-policy"]


async def test_hostile_request_ids_are_replaced(api: Api) -> None:
    response = await api.client().get(
        "/api/v1/health", headers={"X-Request-ID": "bad id\t<script>"}
    )
    assert response.headers["x-request-id"] != "bad id\t<script>"
    assert len(response.headers["x-request-id"]) == 32
