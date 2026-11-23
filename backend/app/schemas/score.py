"""Score DTOs: the Exposure Score with its categories and clickable contributions.

Each contribution says whether it rests on an inference and each category whether it uses
synthetic data, so a client never has to guess either from the explanation text.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import AwareDatetime, BaseModel

from app.domain.enums import ProvenanceKind
from app.domain.records import Score
from app.domain.score import CategoryScore, Contribution, ExposureScore


class ContributionRead(BaseModel):
    category: str
    rule_id: str
    finding_id: UUID | None
    relationship_id: UUID | None
    points: float
    explanation: str
    provenance_kind: ProvenanceKind
    is_inference: bool

    @classmethod
    def from_domain(cls, contribution: Contribution) -> ContributionRead:
        return cls(
            category=contribution.category,
            rule_id=contribution.rule_id,
            finding_id=contribution.finding_id,
            relationship_id=contribution.relationship_id,
            points=contribution.points,
            explanation=contribution.explanation,
            provenance_kind=contribution.provenance_kind,
            is_inference=contribution.is_inference,
        )


class CategoryScoreRead(BaseModel):
    name: str
    label: str
    max_points: float
    raw_points: float
    score: float
    capped: bool
    is_synthetic: bool
    contributions: list[ContributionRead]

    @classmethod
    def from_domain(cls, category: CategoryScore) -> CategoryScoreRead:
        return cls(
            name=category.name,
            label=category.label,
            max_points=category.max_points,
            raw_points=category.raw_points,
            score=category.score,
            capped=category.capped,
            is_synthetic=category.is_synthetic,
            contributions=[ContributionRead.from_domain(c) for c in category.contributions],
        )


class ExposureScoreRead(BaseModel):
    id: UUID
    investigation_id: UUID
    total: float
    total_max: float
    categories: list[CategoryScoreRead]
    scoring_hash: str
    scoring_version: int
    computed_at: AwareDatetime
    is_synthetic: bool
    confidence: float

    @classmethod
    def from_domain(cls, score: ExposureScore) -> ExposureScoreRead:
        return cls(
            id=score.id,
            investigation_id=score.investigation_id,
            total=score.total,
            total_max=score.total_max,
            categories=[CategoryScoreRead.from_domain(c) for c in score.categories],
            scoring_hash=score.scoring_hash,
            scoring_version=score.scoring_version,
            computed_at=score.computed_at,
            is_synthetic=score.is_synthetic,
            confidence=score.confidence,
        )


class ScoreHistoryItem(BaseModel):
    id: UUID
    investigation_id: UUID
    exposure: float
    confidence: float
    scoring_hash: str | None
    computed_at: AwareDatetime
    is_synthetic: bool

    @classmethod
    def from_domain(cls, score: Score, *, is_synthetic: bool) -> ScoreHistoryItem:
        return cls(
            id=score.id,
            investigation_id=score.investigation_id,
            exposure=score.exposure,
            confidence=score.confidence,
            scoring_hash=score.config_sha256,
            computed_at=score.created_at,
            is_synthetic=bool(score.breakdown.get("is_synthetic", is_synthetic)),
        )
