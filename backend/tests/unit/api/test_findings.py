"""/findings and /evidence: filters, explainable confidence, evidence content only on its own."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from app.domain.enums import Role
from tests.unit.api.conftest import Api
from tests.unit.api.helpers import API, new_investigation, scanned_investigation

FINDINGS = f"{API}/findings"


async def test_list_findings_with_explainable_confidence(api: Api) -> None:
    client = await api.as_role()
    done = await scanned_investigation(client)
    case_id = done["investigation"]["id"]

    page = (await client.get(FINDINGS, params={"investigation_id": case_id})).json()

    assert page["total"] == 1
    finding = page["items"][0]
    assert finding["type"] == "domain"
    assert finding["value"] == "example.com"
    assert finding["collector"] == "echo"
    assert finding["provenance_kind"] == "OBSERVED"
    assert finding["is_fact"] is True
    assert finding["is_inference"] is False
    assert finding["is_synthetic"] is True
    assert finding["evidence_id"]
    factors = finding["confidence_factors"]
    assert set(factors["factors"]) == set(factors["weights"])
    assert factors["value"] == finding["confidence"]  # the number shown is the explained one
    assert "content" not in finding


async def test_filters(api: Api) -> None:
    client = await api.as_role()
    done = await scanned_investigation(client)
    params: dict[str, Any] = {"investigation_id": done["investigation"]["id"]}

    async def count(**extra: Any) -> int:
        response = await client.get(FINDINGS, params={**params, **extra})
        assert response.status_code == 200, response.text
        return int(response.json()["total"])

    assert await count(type="domain") == 1
    assert await count(type="email") == 0
    assert await count(type=["email", "domain"]) == 1
    assert await count(provenance="OBSERVED") == 1
    assert await count(provenance="INFERRED") == 0
    assert await count(source="fake_source") == 1
    assert await count(source="other_source") == 0
    assert await count(min_confidence=0.0) == 1
    assert await count(min_confidence=1.0) == 0


async def test_invalid_filters_are_422(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    params = {"investigation_id": case["id"]}
    for bad in (
        {"type": "not_a_type"},
        {"provenance": "GUESSED"},
        {"min_confidence": 1.5},
        {"min_confidence": -0.1},
        {"source": "Bad Source!"},
    ):
        assert (await client.get(FINDINGS, params={**params, **bad})).status_code == 422, bad
    assert (await client.get(FINDINGS)).status_code == 422


async def test_finding_detail_includes_evidence_metadata_and_confidence_factors(api: Api) -> None:
    client = await api.as_role()
    done = await scanned_investigation(client)
    listed = (
        await client.get(FINDINGS, params={"investigation_id": done["investigation"]["id"]})
    ).json()
    finding_id = listed["items"][0]["id"]

    detail = (await client.get(f"{FINDINGS}/{finding_id}")).json()

    assert detail["id"] == finding_id
    assert detail["confidence_factors"] is not None
    assert detail["evidence"]["id"] == detail["evidence_id"]
    assert detail["evidence"]["sha256"]
    assert "content" not in detail["evidence"]  # content lives at /evidence/{id}


async def test_evidence_content_is_only_served_by_the_evidence_endpoint(api: Api) -> None:
    client = await api.as_role()
    done = await scanned_investigation(client)
    case_id = done["investigation"]["id"]
    finding = (await client.get(FINDINGS, params={"investigation_id": case_id})).json()["items"][0]

    evidence = await client.get(f"{API}/evidence/{finding['evidence_id']}")

    assert evidence.status_code == 200
    body = evidence.json()
    assert body["content"] == '{"value": "example.com"}'
    assert body["kind"] == "synthetic"
    assert body["is_synthetic"] is True
    export = (await client.get(f"{API}/investigations/{case_id}/export")).json()
    assert all("content" not in e for e in export["evidence"])


async def test_unknown_ids_are_404(api: Api) -> None:
    client = await api.as_role()
    assert (await client.get(f"{FINDINGS}/{uuid4()}")).status_code == 404
    assert (await client.get(f"{API}/evidence/{uuid4()}")).status_code == 404
    assert (
        await client.get(FINDINGS, params={"investigation_id": str(uuid4())})
    ).status_code == 404


async def test_findings_and_evidence_of_other_users_are_invisible(api: Api) -> None:
    alice = await api.as_role()
    bob = await api.as_role()
    done = await scanned_investigation(alice)
    case_id = done["investigation"]["id"]
    finding = (await alice.get(FINDINGS, params={"investigation_id": case_id})).json()["items"][0]

    assert (await bob.get(f"{FINDINGS}/{finding['id']}")).status_code == 404
    assert (await bob.get(f"{API}/evidence/{finding['evidence_id']}")).status_code == 404
    assert (await bob.get(FINDINGS, params={"investigation_id": case_id})).status_code == 404

    viewer = await api.as_role(Role.VIEWER)
    assert (await viewer.get(f"{FINDINGS}/{finding['id']}")).status_code == 200


async def test_inferences_are_labelled_as_such(api: Api) -> None:
    from app.domain.enums import ProvenanceKind
    from app.domain.finding import Finding

    client = await api.as_role()
    done = await scanned_investigation(client)
    case_id = done["investigation"]["id"]
    async with api.uow_factory() as uow:
        source = (await uow.findings.list_all(UUID(case_id)))[0]
        inferred_finding = Finding(
            type=source.type,
            value="guess.example.com",
            normalized_value="guess.example.com",
            raw_value="guess.example.com",
            source=source.source,
            timestamp=source.timestamp,
            confidence=0.4,
            collector="echo",
            investigation_id=source.investigation_id,
            target_id=source.target_id,
            provenance_kind=ProvenanceKind.INFERRED,
            derived_from=[source.id],
            is_synthetic=True,
        )
        await uow.findings.add_many([inferred_finding])
        await uow.commit()

    page = (
        await client.get(FINDINGS, params={"investigation_id": case_id, "provenance": "INFERRED"})
    ).json()

    assert page["total"] == 1
    inferred = page["items"][0]
    assert inferred["is_inference"] is True
    assert inferred["is_fact"] is False
    assert inferred["derived_from"] == [str(source.id)]
