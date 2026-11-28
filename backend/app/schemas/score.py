"""Score DTOs: the Exposure Score with its categories and clickable contributions.

Each contribution says whether it rests on an inference and each category whether it uses
synthetic data, so a client never has to guess either from the explanation text.

Raw vs normalized (ADR-029): `total` is the raw sum of the categories over a fixed 100;
`normalized_total` is that sum over what the collectors that succeeded in the investigation could
reach (`attainable_max`), x 100, and is the number to present, always with its `coverage`. A
category nothing could reach is `not_evaluated` with `normalized: null`, which is NOT 0. Two scores
are comparable only when they share `scale_version`; scores stored before ADR-029 have none
(`is_legacy_scale: true`) and only carry the raw total.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field

from app.domain.enums import CoverageStatus, ProvenanceKind
from app.domain.records import Score
from app.domain.score import CategoryScore, Contribution, ExposureScore

_LEGACY = " Null in scores stored before the normalized scale (ADR-029)."


class ContributionRead(BaseModel):
    category: str
    rule_id: str
    finding_id: UUID | None
    relationship_id: UUID | None
    points: float
    explanation: str
    provenance_kind: ProvenanceKind
    is_inference: bool
    confidence: float | None = Field(
        description="Confidence of the finding/relationship when the score was computed." + _LEGACY
    )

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
            confidence=contribution.snapshot.confidence if contribution.snapshot else None,
        )


class CategoryScoreRead(BaseModel):
    name: str
    label: str
    max_points: float
    raw_points: float
    score: float = Field(description="Raw score of the category: min(max_points, raw_points).")
    capped: bool
    is_synthetic: bool
    contributions: list[ContributionRead]
    attainable_max: float | None = Field(
        description="Most this category could score with the collectors that succeeded." + _LEGACY
    )
    coverage: float | None = Field(description="attainable_max / max_points, in [0, 1]." + _LEGACY)
    coverage_status: CoverageStatus | None = Field(
        description="complete | partial | not_evaluated (nothing could be measured)." + _LEGACY
    )
    normalized: float | None = Field(
        description=(
            "score / attainable_max, in [0, 1]. Null when the category is not_evaluated: "
            "not evaluated is not 0." + _LEGACY
        )
    )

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
            attainable_max=category.attainable_max,
            coverage=category.coverage,
            coverage_status=category.coverage_status,
            normalized=category.normalized,
        )


class ExposureScoreRead(BaseModel):
    id: UUID
    investigation_id: UUID
    total: float = Field(description="Raw Exposure Score: Σ category scores over a fixed 100.")
    total_max: float
    categories: list[CategoryScoreRead]
    scoring_hash: str
    scoring_version: int
    computed_at: AwareDatetime
    is_synthetic: bool
    confidence: float
    normalized_total: float | None = Field(
        description=(
            "Exposure Score to present: total / attainable_max x 100, in [0, 100]. Read it with "
            "`coverage`." + _LEGACY
        )
    )
    attainable_max: float | None = Field(
        description="Most the collectors that succeeded could score in total." + _LEGACY
    )
    coverage: float | None = Field(
        description="attainable_max / total_max, in [0, 1]: how much could be measured." + _LEGACY
    )
    scale_version: str | None = Field(
        description="Version of the scale; only scores with the same one are comparable." + _LEGACY
    )
    reference_at: AwareDatetime | None = Field(
        description="Instant used for the freshness of the confidences and the score." + _LEGACY
    )
    is_legacy_scale: bool = Field(
        description="True for a score stored before ADR-029: raw total only, no coverage."
    )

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
            normalized_total=score.normalized_total,
            attainable_max=score.attainable_max,
            coverage=score.coverage,
            scale_version=score.scale_version,
            reference_at=score.reference_at,
            is_legacy_scale=score.is_legacy_scale,
        )


class ScoreHistoryItem(BaseModel):
    id: UUID
    investigation_id: UUID
    exposure: float = Field(description="Raw total (see ExposureScoreRead.total).")
    confidence: float
    scoring_hash: str | None
    computed_at: AwareDatetime
    is_synthetic: bool
    normalized_total: float | None = Field(
        description="Normalized total; compare only items with the same scale_version." + _LEGACY
    )
    coverage: float | None = Field(description="How much could be measured, in [0, 1]." + _LEGACY)
    scale_version: str | None = Field(description="Version of the scale." + _LEGACY)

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
            normalized_total=score.normalized_total,
            coverage=score.coverage,
            scale_version=score.scale_version,
        )
