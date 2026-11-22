"""ConfidenceCalculator: golden cases calculated by hand + the individual factors."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from app.core.config import ConfidenceConfig
from app.domain import EvidenceKind, FindingType, ProvenanceKind, RelationType
from app.domain.entity import MATCH_SCORE_KEY
from app.scoring.confidence import ConfidenceCalculator
from tests.conftest import FIXED_NOW
from tests.unit.scoring.builders import golden_config, load_cases, make_finding, make_relationship

CASES = load_cases("confidence_cases.yaml")["cases"]


@pytest.fixture
def cfg() -> ConfidenceConfig:
    return golden_config().confidence


@pytest.fixture
def calc(cfg: ConfidenceConfig) -> ConfidenceCalculator:
    return ConfidenceCalculator(cfg, lambda: FIXED_NOW)


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_golden_cases(calc: ConfidenceCalculator, case: dict[str, Any]) -> None:
    spec = case["finding"]
    finding = make_finding(
        uuid4(),
        FindingType(spec["type"]),
        "x" if spec["type"] == "domain" else "192.0.2.1",
        kind=ProvenanceKind(spec["kind"]),
        source=spec["source"],
        age_days=spec["age_days"],
    )
    kind = EvidenceKind(case["evidence_kind"]) if case["evidence_kind"] else None

    breakdown = calc.for_finding(
        finding, kind, case["independent_sources"], case.get("entity_match", 1.0)
    )

    expected = case["expected"]
    for name in breakdown.factors:
        assert breakdown.factors[name] == pytest.approx(expected[name], abs=1e-6), name
    assert breakdown.cap == expected["cap"]
    assert breakdown.value == expected["value"]  # exact to 4 decimals


def test_breakdown_is_self_consistent(calc: ConfidenceCalculator, cfg: ConfidenceConfig) -> None:
    finding = make_finding(uuid4(), FindingType.NS_RECORD, "ns1.example.com", age_days=10)

    b = calc.for_finding(finding, EvidenceKind.DNS_RESPONSE, 2)

    assert set(b.factors) == set(cfg.weights) == set(b.weights)
    assert b.raw == pytest.approx(sum(b.weights[k] * b.factors[k] for k in b.factors))
    assert b.value == round(min(b.cap, b.raw), 4)
    assert all(0.0 <= v <= 1.0 for v in b.factors.values())


# ----------------------------------------------------------------------------- the factors
def test_unknown_source_uses_default_reliability(calc: ConfidenceCalculator) -> None:
    assert calc.source_reliability("dns") == 0.9
    assert calc.source_reliability("never_heard_of_it") == 0.6


def test_missing_evidence_uses_none_and_unlisted_kind_uses_default(
    calc: ConfidenceCalculator,
) -> None:
    assert calc.evidence_quality(None) == 0.3
    assert calc.evidence_quality(EvidenceKind.DNS_RESPONSE) == 0.9
    assert calc.evidence_quality(EvidenceKind.HTTP_RESPONSE) == 0.5  # not in the table


def test_corroboration_counts_sources_and_saturates(calc: ConfidenceCalculator) -> None:
    assert calc.corroboration(1) == pytest.approx(1 / 3)
    assert calc.corroboration(3) == 1.0
    assert calc.corroboration(10) == 1.0
    assert calc.corroboration(0) == 0.0


def test_freshness_is_one_half_at_the_half_life(calc: ConfidenceCalculator) -> None:
    for finding_type, days in (
        (FindingType.IP_ADDRESS, 30),
        (FindingType.NS_RECORD, 90),
        (FindingType.BREACH_EXPOSURE, 3650),
        (FindingType.DOMAIN, 180),  # not listed => default_half_life_days
    ):
        assert calc.freshness(finding_type, FIXED_NOW - timedelta(days=days)) == 0.5


def test_half_life_depends_on_the_type_table(calc: ConfidenceCalculator) -> None:
    ten_days_ago = FIXED_NOW - timedelta(days=10)
    fast = calc.freshness(FindingType.IP_ADDRESS, ten_days_ago)  # half-life 30
    slow = calc.freshness(FindingType.BREACH_EXPOSURE, ten_days_ago)  # half-life 3650
    assert fast == pytest.approx(0.5 ** (10 / 30))
    assert slow == pytest.approx(0.5 ** (10 / 3650))
    assert fast < slow < 1.0


def test_freshness_of_a_future_timestamp_is_one(calc: ConfidenceCalculator) -> None:
    assert calc.freshness(FindingType.IP_ADDRESS, FIXED_NOW + timedelta(days=5)) == 1.0


def test_freshness_uses_the_injected_clock(cfg: ConfidenceConfig) -> None:
    later: datetime = FIXED_NOW + timedelta(days=30)
    calc = ConfidenceCalculator(cfg, lambda: later)
    assert calc.freshness(FindingType.IP_ADDRESS, FIXED_NOW) == 0.5


def test_facts_always_match_their_entity(calc: ConfidenceCalculator) -> None:
    finding = make_finding(uuid4(), FindingType.IP_ADDRESS, "192.0.2.1")
    assert calc.for_finding(finding, None, 1, entity_match=0.1).factors["entity_match"] == 1.0


@pytest.mark.parametrize("kind", [ProvenanceKind.INFERRED, ProvenanceKind.CORRELATED])
def test_inferences_use_the_entity_resolution_score(
    calc: ConfidenceCalculator, kind: ProvenanceKind
) -> None:
    finding = make_finding(uuid4(), FindingType.IP_ADDRESS, "192.0.2.1", kind=kind)
    assert calc.for_finding(finding, None, 1, entity_match=0.4).factors["entity_match"] == 0.4


def test_changing_a_weight_in_the_config_changes_the_result(cfg: ConfidenceConfig) -> None:
    finding = make_finding(uuid4(), FindingType.NS_RECORD, "ns1.example.com", age_days=10)
    base = ConfidenceCalculator(cfg, lambda: FIXED_NOW).for_finding(
        finding, EvidenceKind.DNS_RESPONSE, 2
    )
    shifted_cfg = cfg.model_copy(
        update={"weights": {**cfg.weights, "freshness": 0.2, "corroboration": 0.1}}
    )

    shifted = ConfidenceCalculator(shifted_cfg, lambda: FIXED_NOW).for_finding(
        finding, EvidenceKind.DNS_RESPONSE, 2
    )

    # corroboration (.667) loses .1 of weight and freshness (.926) gains it: net +0.0259
    assert shifted.value == pytest.approx(base.value + 0.1 * (0.925874 - 2 / 3), abs=1e-3)


# ------------------------------------------------------------------------- relationships
def test_relationship_factors_aggregate_the_supporting_findings(
    calc: ConfidenceCalculator,
) -> None:
    inv = uuid4()
    a = make_finding(inv, FindingType.IP_ADDRESS, "192.0.2.1", source="dns", age_days=0)
    b = make_finding(inv, FindingType.IP_ADDRESS, "192.0.2.1", source="hibp", age_days=30)
    seed = make_finding(inv, FindingType.IP_ADDRESS, "192.0.2.1", source="local_parser", seed=True)
    rel = make_relationship(inv, [a.id, b.id, seed.id], match=0.85)
    kinds = {a.id: EvidenceKind.DNS_RESPONSE, b.id: None, seed.id: EvidenceKind.DNS_RESPONSE}

    breakdown = calc.for_relationship(rel, [a, b, seed], kinds)

    assert breakdown.factors["source_reliability"] == pytest.approx((0.9 + 0.9 + 1.0) / 3)
    assert breakdown.factors["evidence_quality"] == pytest.approx((0.9 + 0.3 + 0.9) / 3)
    assert breakdown.factors["entity_match"] == 0.85
    # dns + hibp are independent; what the user typed (local_parser seed) is not a source
    assert breakdown.factors["corroboration"] == pytest.approx(2 / 3)
    assert breakdown.factors["freshness"] == pytest.approx((1.0 + 0.5 + 1.0) / 3)
    assert breakdown.cap == 0.8  # CORRELATED
    assert breakdown.value <= 0.8


def test_stated_relationship_matches_fully_and_is_capped_by_its_kind(
    calc: ConfidenceCalculator,
) -> None:
    inv = uuid4()
    a = make_finding(inv, FindingType.IP_ADDRESS, "192.0.2.1", source="local_parser")
    rel = make_relationship(inv, [a.id], rel_type=RelationType.RESOLVES_TO)

    breakdown = calc.for_relationship(rel, [a], {a.id: EvidenceKind.TLS_CERTIFICATE})

    assert breakdown.factors["entity_match"] == 1.0
    assert breakdown.cap == 1.0  # OBSERVED


def test_inference_without_match_score_earns_no_match_credit(calc: ConfidenceCalculator) -> None:
    inv = uuid4()
    a = make_finding(inv, FindingType.IP_ADDRESS, "192.0.2.1")
    good = make_relationship(inv, [a.id])
    rel = good.model_copy(update={"metadata": {MATCH_SCORE_KEY: {}}})

    assert calc.for_relationship(rel, [a]).factors["entity_match"] == 0.0


def test_relationship_without_supporting_findings_has_no_basis(
    calc: ConfidenceCalculator,
) -> None:
    rel = make_relationship(uuid4(), [])

    b = calc.for_relationship(rel, [])

    assert b.factors["source_reliability"] == 0.6
    assert b.factors["evidence_quality"] == 0.3
    assert b.factors["corroboration"] == 0.0
    assert b.factors["freshness"] == 0.0
