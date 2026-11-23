"""/graph: subgraph, neighbours, shortest path and export (in-memory store)."""

from __future__ import annotations

from uuid import uuid4

from tests.unit.api.conftest import Api
from tests.unit.api.helpers import API, scanned_investigation, seed_relationship


async def seeded(api: Api) -> tuple[object, str, dict[str, str]]:
    client = await api.as_role()
    done = await scanned_investigation(client)
    case_id = done["investigation"]["id"]
    ids = await seed_relationship(api, case_id)
    return client, case_id, ids


async def test_graph_returns_cytoscape_elements_with_inference_flags(api: Api) -> None:
    client, case_id, ids = await seeded(api)

    response = await client.get(f"{API}/graph/{case_id}")  # type: ignore[attr-defined]

    assert response.status_code == 200
    body = response.json()
    assert body["truncated"] is False
    assert body["found"] is True
    nodes = [e["data"] for e in body["elements"] if "source" not in e["data"]]
    edges = [e["data"] for e in body["elements"] if "source" in e["data"]]
    assert {n["id"] for n in nodes} == {ids["source"], ids["target"]}
    assert edges[0]["provenance_kind"] == "CORRELATED"
    assert edges[0]["is_inference"] is True


async def test_graph_filters(api: Api) -> None:
    client, case_id, _ = await seeded(api)

    only_ip = (await client.get(f"{API}/graph/{case_id}", params={"types": "ip_address"})).json()  # type: ignore[attr-defined]
    assert [e["data"]["type"] for e in only_ip["elements"]] == ["ip_address"]
    strict = (await client.get(f"{API}/graph/{case_id}", params={"min_confidence": 0.9})).json()  # type: ignore[attr-defined]
    assert [e for e in strict["elements"] if "source" in e["data"]] == []
    limited = (await client.get(f"{API}/graph/{case_id}", params={"limit": 1})).json()  # type: ignore[attr-defined]
    assert limited["truncated"] is True
    assert len(limited["elements"]) == 1


async def test_graph_parameter_validation(api: Api) -> None:
    client, case_id, ids = await seeded(api)
    get = client.get  # type: ignore[attr-defined]
    base = f"{API}/graph/{case_id}"

    assert (await get(base, params={"min_confidence": 2})).status_code == 422
    assert (await get(base, params={"limit": 0})).status_code == 422
    assert (await get(base, params={"limit": 2001})).status_code == 422  # graph.max_nodes_returned
    assert (await get(base, params={"types": "nonsense"})).status_code == 422
    neighbors = f"{base}/neighbors/{ids['source']}"
    assert (await get(neighbors, params={"depth": 0})).status_code == 422
    assert (await get(neighbors, params={"depth": 4})).status_code == 422  # max_expand_depth is 3
    assert (await get(neighbors, params={"depth": 3})).status_code == 200


async def test_neighbors(api: Api) -> None:
    client, case_id, ids = await seeded(api)

    response = await client.get(  # type: ignore[attr-defined]
        f"{API}/graph/{case_id}/neighbors/{ids['source']}", params={"depth": 1}
    )

    assert response.status_code == 200
    nodes = {e["data"]["id"] for e in response.json()["elements"] if "source" not in e["data"]}
    assert nodes == {ids["source"], ids["target"]}


async def test_neighbors_of_unknown_or_foreign_entities_are_404(api: Api) -> None:
    client, case_id, ids = await seeded(api)
    get = client.get  # type: ignore[attr-defined]
    assert (await get(f"{API}/graph/{case_id}/neighbors/{uuid4()}")).status_code == 404

    other = await api.as_role()
    other_case = (await scanned_investigation(other))["investigation"]["id"]
    # An entity of ANOTHER investigation must not be reachable through this one.
    assert (await get(f"{API}/graph/{other_case}/neighbors/{ids['source']}")).status_code == 404
    assert (await other.get(f"{API}/graph/{case_id}")).status_code == 404


async def test_shortest_path(api: Api) -> None:
    client, case_id, ids = await seeded(api)
    get = client.get  # type: ignore[attr-defined]

    found = (
        await get(
            f"{API}/graph/{case_id}/path", params={"from": ids["source"], "to": ids["target"]}
        )
    ).json()
    assert found["found"] is True
    assert len([e for e in found["elements"] if "source" in e["data"]]) == 1

    same = (
        await get(
            f"{API}/graph/{case_id}/path", params={"from": ids["source"], "to": ids["source"]}
        )
    ).json()
    assert same["found"] is True

    assert (
        await get(f"{API}/graph/{case_id}/path", params={"from": ids["source"]})
    ).status_code == 422
    assert (
        await get(f"{API}/graph/{case_id}/path", params={"from": ids["source"], "to": str(uuid4())})
    ).status_code == 404


async def test_path_between_unconnected_entities_is_found_false(api: Api) -> None:
    client, case_id, ids = await seeded(api)
    from uuid import UUID

    from app.domain.enums import EntityType
    from app.domain.records import Entity

    async with api.uow_factory() as uow:
        loner = Entity(
            investigation_id=UUID(case_id),
            type=EntityType.EMAIL,
            normalized_value="loner@example.com",
            finding_ids=[],
        )
        await uow.entities.add(loner)
        await uow.commit()
        entities = await uow.entities.list_all(UUID(case_id))
    await api.graph.upsert_entities(entities)

    response = await client.get(  # type: ignore[attr-defined]
        f"{API}/graph/{case_id}/path", params={"from": ids["source"], "to": str(loner.id)}
    )

    assert response.status_code == 200
    assert response.json() == {
        "elements": [],
        "truncated": False,
        "found": False,
        "is_synthetic": False,
    }


async def test_export_json_and_graphml(api: Api) -> None:
    client, case_id, ids = await seeded(api)
    get = client.get  # type: ignore[attr-defined]

    as_json = await get(f"{API}/graph/{case_id}/export")
    assert as_json.status_code == 200
    assert as_json.headers["content-type"].startswith("application/json")
    assert len(as_json.json()["elements"]) == 3

    graphml = await get(f"{API}/graph/{case_id}/export", params={"format": "graphml"})
    assert graphml.status_code == 200
    assert graphml.headers["content-type"].startswith("application/graphml+xml")
    assert "attachment" in graphml.headers["content-disposition"]
    assert "<graphml" in graphml.text
    assert ids["source"] in graphml.text

    assert (await get(f"{API}/graph/{case_id}/export", params={"format": "pdf"})).status_code == 422


async def test_graph_needs_a_configured_store(api: Api) -> None:
    client, case_id, _ = await seeded(api)
    api.app.state.graph_store = None
    api.app.state.graph_driver = None
    from httpx import ASGITransport, AsyncClient

    from tests.unit.api.conftest import BASE_URL

    again = AsyncClient(
        transport=ASGITransport(app=api.app),
        base_url=BASE_URL,
        cookies=client.cookies,  # type: ignore[attr-defined]
    )
    response = await again.get(f"{API}/graph/{case_id}")
    await again.aclose()
    assert response.status_code == 503
    assert response.json()["type"] == "urn:osint:problem:unavailable"
