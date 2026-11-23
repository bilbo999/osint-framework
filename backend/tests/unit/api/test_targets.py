"""/targets: CRUD, per-type value validation, permissions."""

from __future__ import annotations

from uuid import uuid4

import pytest

from app.domain.enums import Role
from tests.unit.api.conftest import Api
from tests.unit.api.helpers import API, add_target, new_investigation

BASE = f"{API}/targets"


async def test_create_list_get_delete(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)

    created = await add_target(client, case["id"], "Example.COM")
    assert created["value"].lower() == "example.com"
    assert created["type"] == "domain"
    assert created["pivot_depth"] == 0
    assert created["is_synthetic"] is False

    listed = (await client.get(BASE, params={"investigation_id": case["id"]})).json()
    assert listed["total"] == 1
    assert (await client.get(f"{BASE}/{created['id']}")).json()["id"] == created["id"]

    assert (await client.delete(f"{BASE}/{created['id']}")).status_code == 204
    assert (await client.get(f"{BASE}/{created['id']}")).status_code == 404
    assert (await client.get(BASE, params={"investigation_id": case["id"]})).json()["total"] == 0


@pytest.mark.parametrize(
    ("type_", "value"),
    [
        ("domain", "not a domain"),
        ("ip_address", "999.1.1.1"),
        ("email", "no-at-sign"),
        ("phone", "abc"),
        ("url", "ftp//broken"),
    ],
)
async def test_invalid_values_are_422(api: Api, type_: str, value: str) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    response = await client.post(
        BASE, json={"investigation_id": case["id"], "type": type_, "value": value}
    )
    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/problem+json")


async def test_other_valid_types_are_accepted(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    for type_, value in (
        ("ip_address", "192.0.2.1"),
        ("email", "someone@example.com"),
        ("username", "example_user"),
        ("url", "https://example.com/path"),
    ):
        await add_target(client, case["id"], value, type_)
    assert (await client.get(BASE, params={"investigation_id": case["id"]})).json()["total"] == 4


async def test_person_targets_accept_seeds(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    response = await client.post(
        BASE,
        json={
            "investigation_id": case["id"],
            "type": "person",
            "value": "Jane Example",
            "seeds": {"first_name": "Jane", "emails": ["jane@example.com"]},
        },
    )
    assert response.status_code == 201
    assert response.json()["seeds"]["emails"] == ["jane@example.com"]
    bad = await client.post(
        BASE,
        json={
            "investigation_id": case["id"],
            "type": "person",
            "value": "Jane Example",
            "seeds": {"emails": ["nope"]},
        },
    )
    assert bad.status_code == 422


async def test_missing_parameters_and_unknown_ids(api: Api) -> None:
    client = await api.as_role()
    assert (await client.get(BASE)).status_code == 422  # investigation_id is required
    assert (await client.get(BASE, params={"investigation_id": str(uuid4())})).status_code == 404
    assert (await client.get(f"{BASE}/{uuid4()}")).status_code == 404
    assert (await client.delete(f"{BASE}/{uuid4()}")).status_code == 404
    assert (
        await client.post(
            BASE, json={"investigation_id": str(uuid4()), "type": "domain", "value": "example.com"}
        )
    ).status_code == 404


async def test_targets_of_other_users_are_invisible(api: Api) -> None:
    alice = await api.as_role()
    bob = await api.as_role()
    case = await new_investigation(alice)
    target = await add_target(alice, case["id"])

    assert (await bob.get(f"{BASE}/{target['id']}")).status_code == 404
    assert (await bob.delete(f"{BASE}/{target['id']}")).status_code == 404
    assert (await bob.get(BASE, params={"investigation_id": case["id"]})).status_code == 404
    assert (
        await bob.post(
            BASE, json={"investigation_id": case["id"], "type": "domain", "value": "example.org"}
        )
    ).status_code == 404


async def test_viewers_can_read_but_not_write_targets(api: Api) -> None:
    analyst = await api.as_role()
    viewer = await api.as_role(Role.VIEWER)
    case = await new_investigation(analyst)
    target = await add_target(analyst, case["id"])

    assert (await viewer.get(f"{BASE}/{target['id']}")).status_code == 200
    assert (
        await viewer.post(
            BASE, json={"investigation_id": case["id"], "type": "domain", "value": "example.org"}
        )
    ).status_code == 403
    assert (await viewer.delete(f"{BASE}/{target['id']}")).status_code == 403


async def test_closed_investigations_refuse_target_changes(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    target = await add_target(client, case["id"])
    await client.post(f"{API}/investigations/{case['id']}/close")

    assert (await client.delete(f"{BASE}/{target['id']}")).status_code == 409
    assert (await client.get(f"{BASE}/{target['id']}")).status_code == 200


async def test_target_changes_are_audited(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    target = await add_target(client, case["id"])
    await client.delete(f"{BASE}/{target['id']}")
    actions = [e.action for e in await api.audit()]
    assert "target.added" in actions
    assert "target.removed" in actions
