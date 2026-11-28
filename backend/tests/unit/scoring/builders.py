"""Builders for the scoring tests (reserved example values only)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import yaml

from app.core.config import ScoringConfig
from app.domain import Finding, FindingType, ProvenanceKind, RelationType
from app.domain.entity import MATCH_SCORE_KEY
from app.domain.finding import USER_SEED_ORIGIN
from app.domain.records import Relationship
from app.domain.score import ExposureScore
from app.scoring.exposure import Capabilities, ExposureCalculator
from tests.conftest import FIXED_NOW
from tests.unit.analyzers.builders import finding

GOLDEN_DIR = Path(__file__).parent / "golden"

#: Everything measurable: one collector that can discover every type, and the correlation ran.
#: The raw Phase 7 tests use it, so attainable == total_max and nothing else changes for them.
EVERYTHING = Capabilities(active={"everything": frozenset(FindingType)}, correlation_active=True)


def score_of(
    calculator: ExposureCalculator,
    investigation_id: UUID,
    findings: Sequence[Finding],
    relationships: Sequence[Relationship] = (),
    *,
    scoring_hash: str = "a" * 64,
    now: datetime = FIXED_NOW,
    capabilities: Capabilities = EVERYTHING,
) -> ExposureScore:
    """`compute` for tests where something IS attainable (fails loudly otherwise)."""
    score = calculator.compute(
        investigation_id,
        findings,
        relationships,
        scoring_hash,
        now,
        capabilities=capabilities,
        reference_at=now,
    )
    assert score is not None, "nothing attainable"
    return score


def golden_config() -> ScoringConfig:
    raw = yaml.safe_load((GOLDEN_DIR / "scoring.yaml").read_text("utf-8"))
    return ScoringConfig.model_validate(raw)


def load_cases(name: str) -> Any:
    return yaml.safe_load((GOLDEN_DIR / name).read_text("utf-8"))


def make_finding(
    investigation_id: UUID,
    finding_type: FindingType,
    value: str,
    *,
    confidence: float = 0.9,
    kind: ProvenanceKind = ProvenanceKind.OBSERVED,
    source: str = "dns",
    metadata: dict[str, Any] | None = None,
    seed: bool = False,
    synthetic: bool = False,
    age_days: float = 0.0,
    derived_from: list[UUID] | None = None,
) -> Finding:
    data = dict(metadata or {})
    if seed:
        data["origin"] = USER_SEED_ORIGIN
    if kind in {ProvenanceKind.INFERRED, ProvenanceKind.CORRELATED} and not derived_from:
        derived_from = [uuid4()]
    return finding(
        investigation_id,
        finding_type,
        value,
        source=source,
        confidence=confidence,
        kind=kind,
        metadata=data,
        synthetic=synthetic,
        at=FIXED_NOW - timedelta(days=age_days),
        derived_from=derived_from,
    )


def make_relationship(
    investigation_id: UUID,
    finding_ids: list[UUID],
    *,
    confidence: float = 0.7,
    rel_type: RelationType = RelationType.POSSIBLY_SAME_AS,
    match: float = 0.85,
) -> Relationship:
    correlated = rel_type is RelationType.POSSIBLY_SAME_AS
    return Relationship(
        investigation_id=investigation_id,
        source_entity_id=uuid4(),
        target_entity_id=uuid4(),
        type=rel_type,
        confidence=confidence,
        provenance_kind=ProvenanceKind.CORRELATED if correlated else ProvenanceKind.OBSERVED,
        finding_ids=finding_ids,
        created_by="correlation" if correlated else "collector:dns_records",
        metadata={MATCH_SCORE_KEY: {"score": match}} if correlated else {},
        created_at=FIXED_NOW,
    )
