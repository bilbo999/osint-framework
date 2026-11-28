"""Phase 7 persistence on SQLite: exposure scores with contributions, finding scoring columns."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from uuid import uuid4

import pytest
from pydantic import JsonValue
from sqlalchemy.exc import IntegrityError

from app.db.uow import UnitOfWork
from app.domain import EvidenceKind, Finding, FindingType, Severity
from app.domain.entity import RelationshipEvidence
from app.domain.enums import CoverageStatus, EntityType, ProvenanceKind, RelationType
from app.domain.records import Entity, Investigation, Relationship, Score
from app.domain.score import (
    CategoryScore,
    ConfidenceBreakdown,
    Contribution,
    ExposureScore,
    FindingScoring,
    ScaleBasis,
)
from app.models import ScoreContributionRow, ScoreRow
from app.repositories.mappers import exposure_to_domain
from app.scoring.exposure import ExposureCalculator
from tests.conftest import FIXED_NOW
from tests.fixtures.builders import make_evidence, make_finding, make_source
from tests.unit.scoring.builders import golden_config, score_of
from tests.unit.scoring.builders import make_finding as scoring_finding

HASH = "b" * 64


async def _seed(uow: UnitOfWork) -> Investigation:
    inv = Investigation(name="seed", created_at=FIXED_NOW, updated_at=FIXED_NOW)
    await uow.investigations.add(inv)
    await uow.sources.upsert_many([make_source("dns")])
    return inv


async def _stored_investigation(
    uow_factory: Callable[[], UnitOfWork],
) -> tuple[Investigation, list[Finding]]:
    """An investigation with an email + a breach finding, both stored."""
    async with uow_factory() as uow:
        inv = await _seed(uow)
        findings = [
            scoring_finding(inv.id, FindingType.EMAIL, "a@example.com", confidence=0.8),
            scoring_finding(
                inv.id,
                FindingType.BREACH_EXPOSURE,
                "breach-1",
                confidence=1.0,
                metadata={"older_than_5_years": True},
            ),
        ]
        for f in findings:
            assert f.evidence is not None
            await uow.evidence.add(f.evidence)
        await uow.findings.add_many(findings)
        await uow.commit()
    return inv, findings


async def test_exposure_score_roundtrips_with_its_contributions(
    uow_factory: Callable[[], UnitOfWork],
) -> None:
    inv, findings = await _stored_investigation(uow_factory)
    cfg = golden_config()
    score = score_of(
        ExposureCalculator(cfg.exposure, cfg.version), inv.id, findings, scoring_hash=HASH
    )
    assert len(score.contributions) == 3  # email, breach, old breach
    assert all(c.snapshot is not None for c in score.contributions)

    async with uow_factory() as uow:
        await uow.scores.add_exposure(score)
        await uow.commit()
    async with uow_factory() as uow:
        loaded = await uow.scores.latest_exposure(inv.id)
        by_id = await uow.scores.get_exposure(score.id)
        plain = await uow.scores.latest(inv.id)

    assert loaded == score  # categories, contributions (in order), hash, version, flags
    assert by_id == score
    # ADR-029: the scale, the coverage per category and every snapshot come back as stored
    assert loaded is not None
    assert loaded.scale_version == score.scale_version
    assert loaded.scale_version is not None
    assert loaded.scale_basis == score.scale_basis
    assert [c.snapshot for c in loaded.contributions] == [c.snapshot for c in score.contributions]
    assert [c.rules for c in loaded.categories] == [c.rules for c in score.categories]
    assert plain is not None
    assert plain.exposure == score.total
    assert plain.normalized_total == score.normalized_total
    assert plain.coverage == score.coverage
    assert plain.scale_version == score.scale_version
    assert plain.reference_at == FIXED_NOW
    assert plain.config_sha256 == HASH
    assert plain.confidence == pytest.approx(score.confidence)


async def test_every_calculation_is_a_new_score_and_the_latest_wins(
    uow_factory: Callable[[], UnitOfWork],
) -> None:
    inv, findings = await _stored_investigation(uow_factory)
    cfg = golden_config()
    calc = ExposureCalculator(cfg.exposure, cfg.version)
    first = score_of(calc, inv.id, findings[:1])
    second = score_of(calc, inv.id, findings, now=FIXED_NOW + timedelta(minutes=5))

    async with uow_factory() as uow:
        await uow.scores.add_exposure(first)
        await uow.scores.add_exposure(second)
        await uow.commit()
    async with uow_factory() as uow:
        assert (await uow.scores.latest_exposure(inv.id)) == second
        assert (await uow.scores.get_exposure(first.id)) == first  # history is kept
        assert len(await uow.scores.list_by_investigation(inv.id)) == 2


async def test_a_plain_score_is_not_an_exposure_score(
    uow_factory: Callable[[], UnitOfWork],
) -> None:
    async with uow_factory() as uow:
        inv = await _seed(uow)
        await uow.scores.add(
            Score(investigation_id=inv.id, exposure=10, confidence=0.5, created_at=FIXED_NOW)
        )
        await uow.commit()
    async with uow_factory() as uow:
        assert await uow.scores.latest_exposure(inv.id) is None


async def test_contributions_link_to_real_findings_and_survive_a_retracted_relationship(
    uow_factory: Callable[[], UnitOfWork],
) -> None:
    inv, findings = await _stored_investigation(uow_factory)
    async with uow_factory() as uow:
        left = Entity(
            investigation_id=inv.id,
            type=EntityType.EMAIL,
            normalized_value="a@example.com",
            created_at=FIXED_NOW,
            updated_at=FIXED_NOW,
        )
        right = left.model_copy(update={"id": uuid4(), "normalized_value": "b@example.com"})
        await uow.entities.add(left)
        await uow.entities.add(right)
        rel = Relationship(
            investigation_id=inv.id,
            source_entity_id=left.id,
            target_entity_id=right.id,
            type=RelationType.POSSIBLY_SAME_AS,
            confidence=0.7,
            provenance_kind=ProvenanceKind.CORRELATED,
            finding_ids=[findings[0].id],
            evidence=[RelationshipEvidence(finding_id=findings[0].id, role="match", weight=1.0)],
            metadata={"match_score": {"score": 0.8}},
            created_at=FIXED_NOW,
        )
        await uow.relationships.add(rel)
        await uow.commit()
    cfg = golden_config()
    score = score_of(ExposureCalculator(cfg.exposure, cfg.version), inv.id, findings, [rel])
    async with uow_factory() as uow:
        await uow.scores.add_exposure(score)
        await uow.commit()

    async with uow_factory() as uow:
        await uow.relationships.delete(rel.id)  # the correlation retracts it later
        await uow.commit()
    async with uow_factory() as uow:
        loaded = await uow.scores.get_exposure(score.id)

    assert loaded is not None
    assert len(loaded.contributions) == len(score.contributions)  # history is intact
    linked = {c.finding_id for c in loaded.contributions if c.finding_id}
    assert linked == {f.id for f in findings}  # real findings, clickable
    retracted = [c for c in loaded.contributions if c.rule_id.startswith("correlation.")]
    assert [(c.relationship_id, c.finding_id) for c in retracted] == [(None, None)]
    # the snapshot survives the retraction: the history must never turn an inference into a fact
    assert [c.provenance_kind for c in retracted] == [ProvenanceKind.CORRELATED]
    assert all(c.is_inference for c in retracted)
    assert [c.is_synthetic for c in loaded.categories] == [c.is_synthetic for c in score.categories]
    # ... and so does what it rested on (ADR-029 (9)): confidence and the linked entities
    (snapshot,) = [c.snapshot for c in retracted]
    assert snapshot is not None
    assert snapshot.subject_kind == "relationship"
    assert snapshot.confidence == pytest.approx(0.7)
    assert snapshot.subject == f"{rel.source_entity_id} -> {rel.target_entity_id}"


_OLD_BREAKDOWN: dict[str, JsonValue] = {
    "total_max": 100,
    "scoring_version": 1,
    "is_synthetic": False,
    "categories": [
        {
            "name": "contact",
            "label": "Contact Exposure",
            "max_points": 15,
            "raw_points": 12.5,
            "score": 12.5,
            "capped": False,
        }
    ],
}


async def test_a_score_stored_before_0008_reads_as_the_legacy_scale(
    uow_factory: Callable[[], UnitOfWork],
) -> None:
    """Breakdown without the ADR-029 keys and NULL scale columns: read back, marked legacy."""
    async with uow_factory() as uow:
        inv = await _seed(uow)
        old = Score(
            investigation_id=inv.id,
            exposure=12.5,
            confidence=0.8,
            config_sha256=HASH,
            created_at=FIXED_NOW,
            breakdown=_OLD_BREAKDOWN,
        )
        await uow.scores.add(old)
        await uow.commit()
    async with uow_factory() as uow:
        loaded = await uow.scores.latest_exposure(inv.id)
        (plain,) = await uow.scores.list_by_investigation(inv.id)

    assert loaded is not None
    assert loaded.is_legacy_scale
    assert loaded.normalized_total is None
    assert loaded.coverage is None
    assert loaded.scale_basis is None
    (contact,) = loaded.categories
    assert contact.is_legacy
    assert contact.coverage_status is None
    assert contact.normalized is None
    assert contact.attainable_max is None
    assert contact.score == 12.5
    assert plain.normalized_total is None
    assert plain.scale_version is None


def test_a_contribution_stored_before_0008_has_no_snapshot() -> None:
    score_id = uuid4()
    contribution_row = ScoreContributionRow(
        id=uuid4(),
        score_id=score_id,
        position=0,
        category="contact",
        rule_id="contact.email",
        finding_id=uuid4(),
        relationship_id=None,
        points=4.0,
        explanation="x",
        provenance_kind=ProvenanceKind.OBSERVED,
        snapshot=None,
    )
    score_row = ScoreRow(
        id=score_id,
        investigation_id=uuid4(),
        exposure=12.5,
        confidence=1.0,
        breakdown=_OLD_BREAKDOWN,
        config_sha256=HASH,
        created_at=FIXED_NOW,
    )

    score = exposure_to_domain(score_row, [contribution_row])

    (contribution,) = score.contributions
    assert contribution.snapshot is None
    assert score.is_legacy_scale


def test_a_normalized_score_cannot_mix_legacy_categories() -> None:
    legacy = CategoryScore(
        name="contact", label="Contact", max_points=15, raw_points=0, score=0, capped=False
    )
    with pytest.raises(ValueError, match="coverage status"):
        ExposureScore(
            investigation_id=uuid4(),
            total=0,
            total_max=100,
            categories=[legacy],
            scoring_hash=HASH,
            scoring_version=1,
            computed_at=FIXED_NOW,
            is_synthetic=False,
            normalized_total=0,
            attainable_max=15,
            coverage=0.15,
            scale_version="c" * 64,
            reference_at=FIXED_NOW,
            scale_basis=ScaleBasis(
                formula_version=2, active_collectors={}, correlation_active=False
            ),
        )
    with pytest.raises(ValueError, match="not evaluated"):
        CategoryScore(
            name="contact",
            label="Contact",
            max_points=15,
            raw_points=0,
            score=0,
            capped=False,
            attainable_max=0,
            coverage=0,
            coverage_status=CoverageStatus.NOT_EVALUATED,
            normalized=0.0,  # "not evaluated" is never 0
        )


async def test_a_contribution_must_point_to_an_existing_finding(
    uow_factory: Callable[[], UnitOfWork],
) -> None:
    async with uow_factory() as uow:
        inv = await _seed(uow)
        category = CategoryScore(
            name="contact",
            label="Contact",
            max_points=15,
            raw_points=1,
            score=1,
            capped=False,
            contributions=[
                Contribution(
                    category="contact",
                    rule_id="contact.email",
                    finding_id=uuid4(),  # not stored
                    points=1,
                    explanation="x",
                    provenance_kind=ProvenanceKind.OBSERVED,
                )
            ],
        )
        score = ExposureScore(
            investigation_id=inv.id,
            total=1,
            total_max=100,
            categories=[category],
            scoring_hash=HASH,
            scoring_version=1,
            computed_at=FIXED_NOW,
            is_synthetic=False,
        )
        with pytest.raises(IntegrityError):
            await uow.scores.add_exposure(score)


def test_contribution_cannot_point_to_finding_and_relationship() -> None:
    with pytest.raises(ValueError, match="not both"):
        Contribution(
            category="contact",
            rule_id="contact.email",
            finding_id=uuid4(),
            relationship_id=uuid4(),
            points=1,
            explanation="x",
            provenance_kind=ProvenanceKind.OBSERVED,
        )


# ---------------------------------------------------------------- finding scoring columns
async def test_finding_scoring_is_stored_and_read_back(
    uow_factory: Callable[[], UnitOfWork],
) -> None:
    async with uow_factory() as uow:
        inv = await _seed(uow)
        evidence = make_evidence(inv.id)
        await uow.evidence.add(evidence)
        finding = make_finding(inv.id, evidence=evidence, confidence=0.9)
        await uow.findings.add_many([finding])
        await uow.commit()
    breakdown = ConfidenceBreakdown(
        factors={"source_reliability": 0.9},
        weights={"source_reliability": 1.0},
        raw=0.9,
        cap=1.0,
        value=0.9,
    )
    update = FindingScoring(
        finding_id=finding.id, confidence=0.4321, breakdown=breakdown, severity=Severity.HIGH
    )

    async with uow_factory() as uow:
        assert (await uow.findings.list_scoring(inv.id))[finding.id].breakdown is None
        await uow.findings.update_scoring([update])
        await uow.findings.update_scoring([])  # no-op
        await uow.commit()
    async with uow_factory() as uow:
        stored = await uow.findings.list_scoring(inv.id)
        reloaded = await uow.findings.get(finding.id)

    assert stored == {finding.id: update}
    assert reloaded is not None
    assert reloaded.confidence == 0.4321  # the domain finding sees the recomputed value


async def test_evidence_kinds_by_ids(uow_factory: Callable[[], UnitOfWork]) -> None:
    async with uow_factory() as uow:
        inv = await _seed(uow)
        dns = make_evidence(inv.id, content="a")
        tls = make_evidence(inv.id, kind=EvidenceKind.TLS_CERTIFICATE, content="b")
        await uow.evidence.add(dns)
        await uow.evidence.add(tls)
        await uow.commit()
    async with uow_factory() as uow:
        kinds = await uow.evidence.kinds_by_ids({dns.id, tls.id, uuid4()})
        assert kinds == {dns.id: EvidenceKind.DNS_RESPONSE, tls.id: EvidenceKind.TLS_CERTIFICATE}
        assert await uow.evidence.kinds_by_ids(set()) == {}
