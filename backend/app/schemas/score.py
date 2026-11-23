"""Score DTOs. The full `ExposureScore` (categories and clickable contributions) is returned as is."""

from __future__ import annotations

from uuid import UUID

from pydantic import AwareDatetime, BaseModel

from app.domain.records import Score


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
