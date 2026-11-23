"""/entities and /relationships."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from tests.unit.api.conftest import Api
from tests.unit.api.helpers import API, new_investigation, scanned_investigation, seed_relationship


async def test_entities_are_listed_filtered_and_fetched(api: Api) -> None:
    client = await api.as_role()
    done = await scanned_investigation(client)
    case_id = done["investigation"]["id"]
    await seed_relationship(api, case_id)

    page = (await client.get(f"{API}/entities", params={"investigation_id": case_id})).json()

    assert page["total"] == 2
    assert {e["type"] for e in page["items"]} == {"domain", "ip_address"}
    only_ips = (
        await client.get(
            f"{API}/entities", params={"investigation_id": case_id, "type": "ip_address"}
        )
    ).json()
    assert [e["normalized_value"] for e in only_ips["items"]] == ["192.0.2.10"]
    entity = only_ips["items"][0]
    assert entity["is_synthetic"] is True
    assert entity["finding_ids"]  # every entity traces back to findings
    assert (await client.get(f"{API}/entities/{entity['id']}")).json()["id"] == entity["id"]


async def test_entity_errors(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    assert (await client.get(f"{API}/entities/{uuid4()}")).status_code == 404
    assert (
        await client.get(f"{API}/entities", params={"investigation_id": case["id"], "type": "x"})
    ).status_code == 422
    assert (await client.get(f"{API}/entities")).status_code == 422
    other = await api.as_role()
    done = await scanned_investigation(client)
    entity = (
        await client.get(
            f"{API}/entities", params={"investigation_id": done["investigation"]["id"]}
        )
    ).json()["items"][0]
    assert (await other.get(f"{API}/entities/{entity['id']}")).status_code == 404


async def test_relationships_flag_inferences(api: Api) -> None:
    client = await api.as_role()
    done = await scanned_investigation(client)
    case_id = done["investigation"]["id"]
    ids = await seed_relationship(api, case_id, provenance="CORRELATED")

    page = (await client.get(f"{API}/relationships", params={"investigation_id": case_id})).json()

    assert page["total"] == 1
    relationship = page["items"][0]
    assert relationship["id"] == ids["relationship"]
    assert relationship["type"] == "RESOLVES_TO"
    assert relationship["provenance_kind"] == "CORRELATED"
    assert relationship["is_inference"] is True
    assert relationship["is_synthetic"] is False
    assert relationship["evidence"][0]["role"] == "subject"
    detail = await client.get(f"{API}/relationships/{ids['relationship']}")
    assert detail.status_code == 200


async def test_relationship_filters_and_errors(api: Api) -> None:
    client = await api.as_role()
    done = await scanned_investigation(client)
    case_id = done["investigation"]["id"]
    await seed_relationship(api, case_id, provenance="DERIVED")
    params: dict[str, Any] = {"investigation_id": case_id}

    async def total(**extra: Any) -> int:
        response = await client.get(f"{API}/relationships", params={**params, **extra})
        assert response.status_code == 200
        return int(response.json()["total"])

    assert await total(type="RESOLVES_TO") == 1
    assert await total(type="OWNS") == 0
    assert await total(min_confidence=0.9) == 0
    assert await total(min_confidence=0.5) == 1
    relationship = (await client.get(f"{API}/relationships", params=params)).json()["items"][0]
    assert relationship["is_inference"] is False  # DERIVED is a deterministic fact
    assert (await client.get(f"{API}/relationships/{uuid4()}")).status_code == 404
    bad = await client.get(f"{API}/relationships", params={**params, "type": "FRIENDS_WITH"})
    assert bad.status_code == 422
    stranger = await api.as_role()
    assert (await stranger.get(f"{API}/relationships/{relationship['id']}")).status_code == 404
