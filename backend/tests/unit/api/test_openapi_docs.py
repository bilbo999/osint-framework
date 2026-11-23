"""§4: the OpenAPI document says what the API really does (run scope, role scopes)."""

from __future__ import annotations

from typing import Any

from tests.unit.api.conftest import Api


async def _spec(api: Api) -> dict[str, Any]:
    response = await api.client().get("/api/v1/openapi.json")
    assert response.status_code == 200
    spec: dict[str, Any] = response.json()
    return spec


async def test_collector_run_documents_that_it_covers_the_whole_investigation(api: Api) -> None:
    spec = await _spec(api)

    operation = spec["paths"]["/api/v1/collectors/{name}/run"]["post"]
    assert "EVERY target of that investigation" in operation["description"]
    assert "422" in operation["description"]
    assert "409" in operation["description"]
    field = spec["components"]["schemas"]["CollectorRunRequest"]["properties"]["target_id"]
    assert "INVESTIGATION only" in field["description"]


async def test_the_api_description_states_what_each_role_can_read(api: Api) -> None:
    description = (await _spec(api))["info"]["description"]

    assert "viewer" in description
    assert "EVERY investigation" in description
    assert "GET /evidence/{id}" in description
    assert "ONLY their own" in description  # analysts
