"""/scores, /reports and /audit."""

from __future__ import annotations

from uuid import UUID, uuid4

from app.domain import FindingType
from app.domain.enums import ProvenanceKind, Role
from app.domain.records import Report
from app.domain.score import CategoryScore, Contribution, ExposureScore
from app.reports.base import ReportFile
from app.scoring.exposure import ExposureCalculator
from tests.fixtures.builders import make_source
from tests.unit.api.conftest import Api
from tests.unit.api.helpers import (
    API,
    add_target,
    new_investigation,
    scan,
    scanned_investigation,
)
from tests.unit.scoring.builders import golden_config, make_finding, score_of


# ----------------------------------------------------------------------------------- scores
async def test_latest_score_history_and_categories(api: Api) -> None:
    client = await api.as_role()
    done = await scanned_investigation(client)
    case_id = done["investigation"]["id"]

    latest = await client.get(f"{API}/scores/{case_id}")
    assert latest.status_code == 200
    body = latest.json()
    assert body["investigation_id"] == case_id
    assert 0 <= body["total"] <= body["total_max"]
    assert body["is_synthetic"] is True
    assert body["scoring_hash"]
    name = body["categories"][0]["name"]

    api.clock.advance(minutes=5)
    await scan(client, case_id, ["echo"])  # a second run => a second score (history)
    history = (await client.get(f"{API}/scores/{case_id}/history")).json()
    assert history["total"] == 2
    first, second = history["items"]
    assert first["computed_at"] > second["computed_at"]  # newest first
    assert first["scoring_hash"] == body["scoring_hash"]

    category = await client.get(f"{API}/scores/{case_id}/categories/{name}")
    assert category.status_code == 200
    assert category.json()["name"] == name
    assert "contributions" in category.json()
    assert (await client.get(f"{API}/scores/{case_id}/categories/nonexistent")).status_code == 404
    assert (await client.get(f"{API}/scores/{case_id}/categories/Bad Name!")).status_code == 422


async def test_no_score_yet_is_404_and_history_is_empty(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    assert (await client.get(f"{API}/scores/{case['id']}")).status_code == 404
    assert (await client.get(f"{API}/scores/{case['id']}/history")).json()["total"] == 0
    assert (await client.get(f"{API}/scores/{uuid4()}")).status_code == 404


async def test_scores_of_other_users_are_invisible(api: Api) -> None:
    owner = await api.as_role()
    stranger = await api.as_role()
    case_id = (await scanned_investigation(owner))["investigation"]["id"]
    for path in ("", "/history", "/categories/anything"):
        assert (await stranger.get(f"{API}/scores/{case_id}{path}")).status_code == 404


async def test_every_contribution_traces_to_a_finding(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    await add_target(client, case["id"], "example.com")
    await scan(client, case["id"], ["echo"])
    body = (await client.get(f"{API}/scores/{case['id']}")).json()
    for category in body["categories"]:
        for contribution in category["contributions"]:
            assert contribution["finding_id"] or contribution["relationship_id"]


async def test_contributions_and_categories_are_labelled(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    contributions = [
        Contribution(
            category=name,
            rule_id=f"{name}.rule",
            points=1.0,
            explanation="x",
            provenance_kind=kind,
        )
        for name, kind in (
            ("social", ProvenanceKind.OBSERVED),
            ("correlation", ProvenanceKind.CORRELATED),
        )
    ]
    categories = [
        CategoryScore(
            name=c.category,
            label=c.category,
            max_points=10,
            raw_points=1,
            score=1,
            capped=False,
            is_synthetic=c.category == "social",
            contributions=[c],
        )
        for c in contributions
    ]
    score = ExposureScore(
        investigation_id=UUID(case["id"]),
        total=2,
        total_max=100,
        categories=categories,
        scoring_hash="a" * 64,
        scoring_version=1,
        computed_at=api.clock(),
        is_synthetic=True,
    )
    async with api.uow_factory() as uow:
        await uow.scores.add_exposure(score)
        await uow.commit()

    body = (await client.get(f"{API}/scores/{case['id']}")).json()
    by_name = {cat["name"]: cat for cat in body["categories"]}
    assert by_name["social"]["is_synthetic"] is True
    assert by_name["correlation"]["is_synthetic"] is False
    observed = by_name["social"]["contributions"][0]
    inferred = by_name["correlation"]["contributions"][0]
    assert (observed["provenance_kind"], observed["is_inference"]) == ("OBSERVED", False)
    assert (inferred["provenance_kind"], inferred["is_inference"]) == ("CORRELATED", True)

    one = (await client.get(f"{API}/scores/{case['id']}/categories/correlation")).json()
    assert one["is_synthetic"] is False
    assert one["contributions"][0]["is_inference"] is True


async def test_the_score_is_normalized_with_its_coverage_and_scale(api: Api) -> None:
    """ADR-029: the harness's `echo` collector only emits domains (no rule scores them) and the
    correlation ran, so only the correlation category could be measured."""
    client = await api.as_role()
    case_id = (await scanned_investigation(client))["investigation"]["id"]

    body = (await client.get(f"{API}/scores/{case_id}")).json()

    assert body["is_legacy_scale"] is False
    assert len(body["scale_version"]) == 64
    assert body["reference_at"] is not None
    assert body["attainable_max"] == 5
    assert body["coverage"] == 0.05
    assert 0 <= body["normalized_total"] <= 100
    by_name = {c["name"]: c for c in body["categories"]}
    assert by_name["correlation"]["coverage_status"] == "complete"
    assert by_name["correlation"]["normalized"] is not None
    for name in ("identity", "contact", "credential", "social", "infrastructure", "historical"):
        assert by_name[name]["coverage_status"] == "not_evaluated"
        assert by_name[name]["normalized"] is None  # not evaluated is null, never 0
        assert by_name[name]["attainable_max"] == 0
    one = (await client.get(f"{API}/scores/{case_id}/categories/contact")).json()
    assert one["normalized"] is None
    history = (await client.get(f"{API}/scores/{case_id}/history")).json()["items"]
    assert history[0]["scale_version"] == body["scale_version"]
    assert history[0]["normalized_total"] == body["normalized_total"]
    assert history[0]["coverage"] == body["coverage"]


async def test_a_score_from_before_the_normalized_scale_is_marked_legacy(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    legacy = ExposureScore(  # what a score stored before migration 0008 reads as
        investigation_id=UUID(case["id"]),
        total=7.5,
        total_max=100,
        categories=[
            CategoryScore(
                name="social",
                label="Social",
                max_points=15,
                raw_points=7.5,
                score=7.5,
                capped=False,
                contributions=[
                    Contribution(
                        category="social",
                        rule_id="social.account",
                        points=7.5,
                        explanation="x",
                        provenance_kind=ProvenanceKind.OBSERVED,
                    )
                ],
            )
        ],
        scoring_hash="a" * 64,
        scoring_version=1,
        computed_at=api.clock(),
        is_synthetic=False,
    )
    async with api.uow_factory() as uow:
        await uow.scores.add_exposure(legacy)
        await uow.commit()

    body = (await client.get(f"{API}/scores/{case['id']}")).json()
    (history,) = (await client.get(f"{API}/scores/{case['id']}/history")).json()["items"]

    assert body["is_legacy_scale"] is True
    assert body["total"] == 7.5  # only the raw total exists on the old scale
    for key in ("normalized_total", "attainable_max", "coverage", "scale_version", "reference_at"):
        assert body[key] is None
    (social,) = body["categories"]
    assert (social["coverage_status"], social["normalized"], social["coverage"]) == (None,) * 3
    assert social["contributions"][0]["confidence"] is None  # no snapshot before ADR-029
    assert (history["normalized_total"], history["scale_version"]) == (None, None)


async def test_contributions_carry_the_confidence_they_were_computed_with(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)
    inv = UUID(case["id"])
    account = make_finding(inv, FindingType.ACCOUNT_PRESENCE, "github:jroe", confidence=0.8)
    async with api.uow_factory() as uow:
        await uow.sources.upsert_many([make_source("dns")])
        assert account.evidence is not None
        await uow.evidence.add(account.evidence)
        await uow.findings.add_many([account])
        await uow.scores.add_exposure(
            score_of(ExposureCalculator(golden_config().exposure), inv, [account])
        )
        await uow.commit()

    body = (await client.get(f"{API}/scores/{case['id']}")).json()

    social = next(c for c in body["categories"] if c["name"] == "social")
    (contribution,) = social["contributions"]
    assert contribution["finding_id"] == str(account.id)
    assert contribution["confidence"] == 0.8


async def test_the_openapi_explains_raw_normalized_and_not_evaluated(api: Api) -> None:
    client = await api.as_role()
    schemas = (await client.get(f"{API}/openapi.json")).json()["components"]["schemas"]
    exposure = schemas["ExposureScoreRead"]["properties"]
    category = schemas["CategoryScoreRead"]["properties"]
    assert "Raw" in exposure["total"]["description"]
    assert "coverage" in exposure["normalized_total"]["description"]
    assert "same one are comparable" in exposure["scale_version"]["description"]
    assert "not evaluated is not 0" in category["normalized"]["description"]


# ---------------------------------------------------------------------------------- reports
class FakeRenderer:
    def __init__(self, api: Api) -> None:
        self.api = api

    async def generate(
        self, investigation_id: UUID, report_format: str, title: str | None, *, actor: str
    ) -> Report:
        report = Report(
            investigation_id=investigation_id,
            format=report_format,
            title=title or "report",
            file_path="var/reports/x.json",
            sha256="a" * 64,
            created_at=self.api.clock(),
        )
        async with self.api.uow_factory() as uow:
            await uow.reports.add(report)
            await uow.commit()
        return report

    async def read(self, report: Report) -> ReportFile:
        return ReportFile(b'{"ok": true}', "application/json", "report.json")


async def test_reports_are_501_without_a_renderer(api: Api) -> None:
    client = await api.as_role()
    case = await new_investigation(client)

    created = await client.post(
        f"{API}/reports", json={"investigation_id": case["id"], "format": "html"}
    )

    assert created.status_code == 501
    assert created.headers["content-type"].startswith("application/problem+json")
    assert (await client.get(f"{API}/reports/{uuid4()}/download")).status_code == 501
    assert (await client.get(f"{API}/reports", params={"investigation_id": case["id"]})).json()[
        "total"
    ] == 0


async def test_reports_with_a_renderer(api: Api) -> None:
    api.app.state.report_renderer = FakeRenderer(api)
    client = await api.as_role()
    case = await new_investigation(client)

    created = await client.post(
        f"{API}/reports", json={"investigation_id": case["id"], "format": "json", "title": "Q1"}
    )
    assert created.status_code == 201
    report = created.json()
    assert report["available"] is True
    assert "file_path" not in report  # server paths are not exposed

    listed = (await client.get(f"{API}/reports", params={"investigation_id": case["id"]})).json()
    assert [r["id"] for r in listed["items"]] == [report["id"]]
    download = await client.get(f"{API}/reports/{report['id']}/download")
    assert download.status_code == 200
    assert download.content == b'{"ok": true}'
    assert "attachment" in download.headers["content-disposition"]

    assert (await client.get(f"{API}/reports/{uuid4()}/download")).status_code == 404
    bad = await client.post(
        f"{API}/reports", json={"investigation_id": case["id"], "format": "exe"}
    )
    assert bad.status_code == 422


async def test_report_permissions(api: Api) -> None:
    api.app.state.report_renderer = FakeRenderer(api)
    owner = await api.as_role()
    viewer = await api.as_role(Role.VIEWER)
    stranger = await api.as_role()
    case = await new_investigation(owner)
    payload = {"investigation_id": case["id"], "format": "json"}
    report = (await owner.post(f"{API}/reports", json=payload)).json()

    assert (await viewer.post(f"{API}/reports", json=payload)).status_code == 403
    assert (await viewer.get(f"{API}/reports/{report['id']}/download")).status_code == 200
    assert (await stranger.post(f"{API}/reports", json=payload)).status_code == 404
    assert (await stranger.get(f"{API}/reports/{report['id']}/download")).status_code == 404


# ------------------------------------------------------------------------------------ audit
async def test_audit_is_admin_only(api: Api) -> None:
    analyst = await api.as_role(Role.ANALYST)
    viewer = await api.as_role(Role.VIEWER)
    assert (await analyst.get(f"{API}/audit")).status_code == 403
    assert (await viewer.get(f"{API}/audit")).status_code == 403
    assert (await api.client().get(f"{API}/audit")).status_code == 401


async def test_audit_lists_newest_first_with_filters(api: Api) -> None:
    admin = await api.as_role(Role.ADMIN)
    case = await new_investigation(admin, "audited")
    api.clock.advance(minutes=1)
    await admin.patch(f"{API}/investigations/{case['id']}", json={"name": "renamed"})

    page = (await admin.get(f"{API}/audit")).json()
    actions = [e["action"] for e in page["items"]]
    assert actions[0] == "investigation.updated"
    assert "auth.login_succeeded" in actions
    assert "investigation.created" in actions

    only = (await admin.get(f"{API}/audit", params={"action": "investigation.created"})).json()
    assert [e["action"] for e in only["items"]] == ["investigation.created"]
    by_case = (await admin.get(f"{API}/audit", params={"investigation_id": case["id"]})).json()
    assert {e["action"] for e in by_case["items"]} == {
        "investigation.created",
        "investigation.updated",
    }
    assert (await admin.get(f"{API}/audit", params={"limit": 1})).json()["items"].__len__() == 1
    assert (await admin.get(f"{API}/audit", params={"limit": 1000})).status_code == 422
