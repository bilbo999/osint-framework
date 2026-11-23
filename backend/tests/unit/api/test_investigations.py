"""/investigations: CRUD, permissions per role, scan/progress, duplicate, delete, export."""

from __future__ import annotations

from uuid import uuid4

from httpx import AsyncClient

from app.domain.enums import Role
from app.services.investigations import DELETE_INVESTIGATION_OPERATION
from tests.unit.api.conftest import Api
from tests.unit.api.helpers import API, add_target, new_investigation, scan, scanned_investigation

BASE = f"{API}/investigations"


async def test_crud_happy_path(api: Api) -> None:
    client = await api.as_role(Role.ANALYST)

    created = await new_investigation(client, "Acme exposure", description="first pass")
    assert created["status"] == "draft"
    assert created["is_synthetic"] is False
    path = f"{BASE}/{created['id']}"

    assert (await client.get(path)).json()["name"] == "Acme exposure"
    patched = await client.patch(path, json={"name": "Acme review", "description": ""})
    assert patched.status_code == 200
    assert patched.json()["name"] == "Acme review"
    assert patched.json()["description"] == ""
    listed = (await client.get(BASE)).json()
    assert listed["total"] == 1
    assert [i["id"] for i in listed["items"]] == [created["id"]]
    assert (await client.delete(path)).status_code == 204
    assert (await client.get(path)).status_code == 404


async def test_pagination_envelope_and_limits(api: Api) -> None:
    client = await api.as_role()
    for index in range(3):
        await new_investigation(client, f"case {index}")

    page = (await client.get(BASE, params={"limit": 2, "offset": 1})).json()

    assert (page["total"], page["limit"], page["offset"], len(page["items"])) == (3, 2, 1, 2)
    assert (await client.get(BASE, params={"limit": 501})).status_code == 422
    assert (await client.get(BASE, params={"limit": 0})).status_code == 422
    assert (await client.get(BASE, params={"offset": -1})).status_code == 422
    assert (await client.get(BASE, params={"limit": 500})).status_code == 200


async def test_validation_errors(api: Api) -> None:
    client = await api.as_role()
    assert (await client.post(BASE, json={})).status_code == 422
    assert (await client.post(BASE, json={"name": "x", "unexpected": 1})).status_code == 422
    assert (await client.post(BASE, json={"name": "x" * 201})).status_code == 422
    created = await new_investigation(client)
    assert (await client.patch(f"{BASE}/{created['id']}", json={})).status_code == 422


async def test_unknown_id_is_404(api: Api) -> None:
    client = await api.as_role()
    for call in (client.get, client.delete):
        assert (await call(f"{BASE}/{uuid4()}")).status_code == 404
    assert (await client.post(f"{BASE}/{uuid4()}/scan")).status_code == 404
    assert (await client.get(f"{BASE}/{uuid4()}/progress")).status_code == 404


async def test_analysts_only_see_their_own_investigations(api: Api) -> None:
    alice = await api.as_role(Role.ANALYST)
    bob = await api.as_role(Role.ANALYST)
    mine = await new_investigation(alice, "alice case")
    path = f"{BASE}/{mine['id']}"

    # 404, never 403: another analyst cannot even learn that it exists.
    for response in (
        await bob.get(path),
        await bob.patch(path, json={"name": "hijack"}),
        await bob.delete(path),
        await bob.post(f"{path}/scan"),
        await bob.post(f"{path}/close"),
        await bob.post(f"{path}/duplicate"),
        await bob.get(f"{path}/progress"),
        await bob.get(f"{path}/export"),
    ):
        assert response.status_code == 404, response.request.url
    assert (await bob.get(BASE)).json()["total"] == 0
    assert (await alice.get(path)).status_code == 200


async def test_viewers_read_everything_but_change_nothing(api: Api) -> None:
    analyst = await api.as_role(Role.ANALYST)
    viewer = await api.as_role(Role.VIEWER)
    case = await new_investigation(analyst)
    path = f"{BASE}/{case['id']}"

    assert (await viewer.get(path)).status_code == 200
    assert (await viewer.get(BASE)).json()["total"] == 1
    assert (await viewer.post(BASE, json={"name": "no"})).status_code == 403
    assert (await viewer.patch(path, json={"name": "no"})).status_code == 403
    assert (await viewer.delete(path)).status_code == 403
    assert (await viewer.post(f"{path}/scan")).status_code == 403
    assert (await viewer.post(f"{path}/close")).status_code == 403


async def test_admins_manage_every_investigation(api: Api) -> None:
    analyst = await api.as_role(Role.ANALYST)
    admin = await api.as_role(Role.ADMIN)
    case = await new_investigation(analyst)
    path = f"{BASE}/{case['id']}"

    assert (await admin.patch(path, json={"name": "renamed"})).status_code == 200
    assert (await admin.get(BASE)).json()["total"] == 1
    assert (await admin.delete(path)).status_code == 204


async def test_requests_without_credentials_are_401(api: Api) -> None:
    client = api.client()
    assert (await client.get(BASE)).status_code == 401
    assert (await client.post(BASE, json={"name": "x"})).status_code == 401


async def test_close_reopen_and_closed_is_read_only(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    path = f"{BASE}/{case['id']}"

    closed = await client.post(f"{path}/close")
    assert closed.json()["status"] == "closed"
    assert closed.json()["closed_at"] is not None
    assert (await client.patch(path, json={"name": "x"})).status_code == 409
    assert (await client.post(f"{path}/scan")).status_code == 409

    reopened = await client.post(f"{path}/reopen")
    assert reopened.json()["status"] == "draft"
    assert (await client.patch(path, json={"name": "x"})).status_code == 200


async def test_duplicate_copies_targets_but_not_findings(api: Api) -> None:
    client = await api.as_role()
    done = await scanned_investigation(client)
    source = done["investigation"]

    copy = await client.post(f"{BASE}/{source['id']}/duplicate", json={"name": "second pass"})

    assert copy.status_code == 201
    assert copy.json()["name"] == "second pass"
    assert copy.json()["id"] != source["id"]
    targets = (
        await client.get(f"{API}/targets", params={"investigation_id": copy.json()["id"]})
    ).json()
    assert [t["value"] for t in targets["items"]] == ["example.com"]
    findings = await client.get(f"{API}/findings", params={"investigation_id": copy.json()["id"]})
    assert findings.json()["total"] == 0
    default_name = await client.post(f"{BASE}/{source['id']}/duplicate")
    assert default_name.json()["name"] == "scanned (copy)"


async def test_scan_returns_202_with_a_job_id_and_progress_reflects_the_runs(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    await add_target(client, case["id"])

    accepted = await scan(client, case["id"], ["echo"])

    assert accepted["job_id"].startswith("inline-")
    assert accepted["investigation_id"] == case["id"]
    progress = (await client.get(f"{BASE}/{case['id']}/progress")).json()
    assert progress["status"] == "completed"
    assert progress["total"] == progress["finished"] == 1
    assert progress["collectors"][0]["collector"] == "echo"
    assert progress["collectors"][0]["status"] == "success"
    assert progress["collectors"][0]["findings"] == 1
    assert progress["is_synthetic"] is False
    runs = (
        await client.get(f"{API}/collectors/runs", params={"investigation_id": case["id"]})
    ).json()
    assert runs["total"] == 1


async def test_scan_without_a_body_runs_every_enabled_collector(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    await add_target(client, case["id"])

    assert (await client.post(f"{BASE}/{case['id']}/scan")).status_code == 202

    progress = (await client.get(f"{BASE}/{case['id']}/progress")).json()
    assert {c["collector"] for c in progress["collectors"]} == {"echo", "keyed"}
    by_name = {c["collector"]: c["status"] for c in progress["collectors"]}
    assert by_name["echo"] == "success"


async def test_scan_rejects_unknown_collectors_and_busy_investigations(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    await add_target(client, case["id"])

    unknown = await client.post(f"{BASE}/{case['id']}/scan", json={"collectors": ["nope"]})
    assert unknown.status_code == 422
    assert "nope" in unknown.json()["detail"]
    assert (
        await client.post(f"{BASE}/{case['id']}/scan", json={"collectors": []})
    ).status_code == 422

    from uuid import UUID

    from app.domain.enums import InvestigationStatus

    async with api.uow_factory() as uow:
        await uow.investigations.set_status(
            UUID(case["id"]), InvestigationStatus.RUNNING, now=api.clock()
        )
        await uow.commit()
    busy = await client.post(f"{BASE}/{case['id']}/scan")
    assert busy.status_code == 409


async def test_scan_failing_to_enqueue_does_not_leave_the_investigation_queued(api: Api) -> None:
    class BrokenQueue:
        async def enqueue_investigation(self, *_a: object, **_k: object) -> str:
            raise ConnectionError("redis down")

    client = await api.as_role()
    case = await new_investigation(client)
    await add_target(client, case["id"])
    api.app.state.job_queue = BrokenQueue()
    from httpx import ASGITransport, AsyncClient

    from tests.unit.api.conftest import BASE_URL

    quiet = AsyncClient(
        transport=ASGITransport(app=api.app, raise_app_exceptions=False),
        base_url=BASE_URL,
        cookies=client.cookies,
        headers=dict(client.headers),
    )
    response = await quiet.post(f"{BASE}/{case['id']}/scan")
    await quiet.aclose()

    assert response.status_code == 500
    assert (await client.get(f"{BASE}/{case['id']}")).json()["status"] == "draft"


async def test_delete_removes_everything_and_queues_the_graph_deletion(api: Api) -> None:
    client = await api.as_role()
    done = await scanned_investigation(client)
    investigation_id = done["investigation"]["id"]
    from uuid import UUID

    async with api.uow_factory() as uow:
        key = UUID(investigation_id)
        assert await uow.findings.count_by_investigation(key) > 0
        assert await uow.evidence.list_by_investigation(key)
        assert await uow.scores.latest_exposure(key) is not None

    assert (await client.delete(f"{BASE}/{investigation_id}")).status_code == 204

    async with api.uow_factory() as uow:
        assert await uow.findings.count_by_investigation(key) == 0
        assert await uow.evidence.list_by_investigation(key) == []
        assert await uow.scores.list_by_investigation(key) == []
        assert await uow.reports.list_by_investigation(key) == []
        assert await uow.targets.list_by_investigation(key) == []
        assert await uow.entities.list_all(key) == []
        assert await uow.collector_runs.list_by_investigation(key) == []
        pending = await uow.outbox.list_pending(limit=50)
        assert any(
            e.operation == DELETE_INVESTIGATION_OPERATION and e.investigation_id == key
            for e in pending
        )


async def test_export_contains_everything_with_provenance(api: Api) -> None:
    client = await api.as_role()
    done = await scanned_investigation(client)
    investigation_id = done["investigation"]["id"]

    response = await client.get(f"{BASE}/{investigation_id}/export")

    assert response.status_code == 200
    body = response.json()
    assert body["schema_version"] == "1"
    assert body["investigation"]["id"] == investigation_id
    assert body["is_synthetic"] is True  # the fake source is synthetic
    assert [t["value"] for t in body["targets"]] == ["example.com"]
    finding = body["findings"][0]
    assert finding["provenance_kind"] == "OBSERVED"
    assert finding["is_fact"] is True
    assert finding["evidence_id"] == body["evidence"][0]["id"]
    assert body["includes_raw_evidence"] is False
    assert "content" not in body["evidence"][0]  # reports.include_raw_evidence is false
    assert body["exposure_score"] is not None
    assert body["entities"]
    assert body["collector_runs"][0]["collector"] == "echo"
    assert any(e.action == "investigation.exported" for e in await api.audit())


async def test_synthetic_investigations_are_flagged_everywhere(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client, "demo", is_synthetic=True)
    await add_target(client, case["id"])
    assert case["is_synthetic"] is True
    target = (await client.get(f"{API}/targets", params={"investigation_id": case["id"]})).json()
    assert target["items"][0]["is_synthetic"] is True
    progress = (await client.get(f"{BASE}/{case['id']}/progress")).json()
    assert progress["is_synthetic"] is True


async def test_mutations_are_audited_with_the_actor(api: Api) -> None:
    analyst = await api.create_user(Role.ANALYST)
    client = await api.login(analyst)
    case = await new_investigation(client)
    await client.patch(f"{BASE}/{case['id']}", json={"name": "new"})
    await client.post(f"{BASE}/{case['id']}/close")
    await client.post(f"{BASE}/{case['id']}/reopen")

    events = [e for e in await api.audit() if e.action.startswith("investigation.")]
    assert {e.action for e in events} == {
        "investigation.created",
        "investigation.updated",
        "investigation.closed",
        "investigation.reopened",
    }
    assert {e.actor for e in events} == {f"user:{analyst.id}"}

    # Deleting removes the investigation's own trail (full deletion) but keeps who deleted what.
    await client.delete(f"{BASE}/{case['id']}")
    remaining = [e for e in await api.audit() if e.action.startswith("investigation.")]
    assert [(e.action, e.actor) for e in remaining] == [
        ("investigation.deleted", f"user:{analyst.id}")
    ]


# ------------------------------------------------- B5: a scan that would run nothing is refused
async def _status(client: AsyncClient, investigation_id: str) -> str:
    return str((await client.get(f"{BASE}/{investigation_id}")).json()["status"])


async def test_scan_without_any_target_is_refused_and_changes_nothing(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)

    response = await client.post(f"{BASE}/{case['id']}/scan")

    assert response.status_code == 422
    assert "supports any target" in response.json()["detail"]
    assert await _status(client, case["id"]) == "draft"
    assert not [e for e in await api.audit() if e.action == "investigation.scan_requested"]


async def test_scan_whose_collectors_support_no_target_type_is_refused(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    await add_target(client, case["id"], "192.0.2.1", "ip_address")  # echo/keyed only do domains

    response = await client.post(f"{BASE}/{case['id']}/scan")

    assert response.status_code == 422
    assert await _status(client, case["id"]) == "draft"


async def test_running_a_disabled_collector_leaves_a_completed_investigation_alone(
    api: Api,
) -> None:
    admin = await api.as_role(Role.ADMIN)
    done = await scanned_investigation(admin)
    investigation_id = done["investigation"]["id"]
    assert await _status(admin, investigation_id) in {"completed", "completed_with_warnings"}
    before = await _status(admin, investigation_id)
    await admin.patch(f"{API}/collectors/echo", json={"enabled": False})

    response = await admin.post(
        f"{API}/collectors/echo/run", json={"target_id": done["target"]["id"]}
    )

    assert response.status_code == 422
    assert "disabled" in response.json()["detail"]
    assert await _status(admin, investigation_id) == before  # not FAILED, not QUEUED


# ------------------------------------------------------- M5: a run whose worker died is expired
async def _mark_running(api: Api, investigation_id: str) -> None:
    from uuid import UUID

    from app.domain.enums import InvestigationStatus

    async with api.uow_factory() as uow:
        await uow.investigations.set_status(
            UUID(investigation_id), InvestigationStatus.RUNNING, now=api.clock()
        )
        await uow.commit()


async def test_a_run_that_outlived_its_limit_can_be_scanned_again(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    await add_target(client, case["id"])
    await _mark_running(api, case["id"])
    execution = api.app.state.config.settings.execution
    limit = execution.investigation_timeout_seconds + execution.stale_run_margin_seconds

    api.clock.advance(seconds=limit - 1)  # still within its time: a worker may be on it
    assert (await client.post(f"{BASE}/{case['id']}/scan")).status_code == 409
    api.clock.advance(seconds=2)  # past the limit: the worker is gone
    response = await client.post(f"{BASE}/{case['id']}/scan")

    assert response.status_code == 202
    expired = [e for e in await api.audit() if e.action == "investigation.run_expired"]
    assert len(expired) == 1
    requested = [e for e in await api.audit() if e.action == "investigation.scan_requested"]
    assert requested[-1].details["previous_status"] == "failed"  # what the expiry made of it


async def test_a_queued_investigation_never_expires(api: Api) -> None:
    from uuid import UUID

    from app.domain.enums import InvestigationStatus

    client = await api.as_role()
    case = await new_investigation(client)
    await add_target(client, case["id"])
    async with api.uow_factory() as uow:
        await uow.investigations.set_status(
            UUID(case["id"]), InvestigationStatus.QUEUED, now=api.clock()
        )
        await uow.commit()

    api.clock.advance(hours=7)  # waiting behind other jobs is fine; re-queueing would run it twice

    assert (await client.post(f"{BASE}/{case['id']}/scan")).status_code == 409


async def test_a_dead_run_can_be_deleted_but_a_live_one_cannot(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    await _mark_running(api, case["id"])

    assert (await client.delete(f"{BASE}/{case['id']}")).status_code == 409
    api.clock.advance(seconds=3600)
    assert (await client.delete(f"{BASE}/{case['id']}")).status_code == 204


# ------------------------------------------------------------------- B12: who owns a duplicate
async def test_a_duplicate_belongs_to_whoever_makes_it_not_to_the_original_owner(api: Api) -> None:
    from uuid import UUID

    analyst = await api.create_user(Role.ANALYST)
    admin = await api.create_user(Role.ADMIN)
    analyst_client = await api.login(analyst)
    case = await new_investigation(analyst_client)

    copy = await (await api.login(admin)).post(f"{BASE}/{case['id']}/duplicate")

    assert copy.status_code == 201
    async with api.uow_factory() as uow:
        original = await uow.investigations.get(UUID(case["id"]))
        duplicate = await uow.investigations.get(UUID(copy.json()["id"]))
    assert original is not None
    assert duplicate is not None
    assert original.owner_id == analyst.id
    assert duplicate.owner_id == admin.id
    # ...so the analyst does not see the admin's copy
    assert (await analyst_client.get(f"{BASE}/{duplicate.id}")).status_code == 404
