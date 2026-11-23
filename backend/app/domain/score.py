"""Score contracts (Phase 7): explainable confidence and Exposure Score. Pure data, no I/O.

Exposure and Confidence are different concepts (SPECS.md §12): exposure says *how much* is
publicly visible, confidence says *how sure* we are about one finding. Neither stands in for
the other; `ExposureScore.confidence` is only the evidence base reported next to the score.
"""

from __future__ import annotations

from typing import Annotated, Self
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.domain.enums import ProvenanceKind, Severity


class ConfidenceBreakdown(BaseModel):
    """Why a finding (or relationship) has the confidence it has (ADR-007, A.2)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    factors: dict[str, float] = Field(description="The five factors, each in [0, 1].")
    weights: dict[str, float] = Field(description="confidence.weights used (sum to 1).")
    raw: float = Field(description="Σ weight·factor, before the provenance cap.")
    cap: float = Field(description="confidence.provenance_caps[provenance kind].")
    value: float = Field(ge=0.0, le=1.0, description="min(cap, raw) rounded for persistence.")


class FindingScoring(BaseModel):
    """What Phase 7 stores next to a finding (columns confidence, confidence_factors, severity)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    finding_id: UUID
    confidence: float = Field(ge=0.0, le=1.0)
    breakdown: ConfidenceBreakdown | None = None
    severity: Severity | None = None


class Contribution(BaseModel):
    """One clickable piece of the score: a finding (or relationship) and the points it adds."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    category: str
    rule_id: str
    finding_id: UUID | None = None
    relationship_id: UUID | None = None
    points: float = Field(ge=0.0)
    explanation: str
    provenance_kind: ProvenanceKind = Field(
        description="Provenance of the finding/relationship behind the points (snapshot)."
    )

    @property
    def is_inference(self) -> bool:
        """INFERRED and CORRELATED data are conclusions, never observations (CLAUDE.md rule 3)."""
        return self.provenance_kind in {ProvenanceKind.INFERRED, ProvenanceKind.CORRELATED}

    @model_validator(mode="after")
    def _one_subject(self) -> Self:
        if self.finding_id is not None and self.relationship_id is not None:
            raise ValueError("a contribution points to a finding or a relationship, not both")
        return self


class CategoryScore(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    label: str
    max_points: float
    raw_points: float = Field(description="Σ contributions.points, before saturation.")
    score: float = Field(description="min(max_points, raw_points).")
    capped: bool = Field(description="True when the category saturated at max_points.")
    is_synthetic: bool = Field(
        default=False, description="True when any contribution comes from synthetic data."
    )
    contributions: list[Contribution] = Field(default_factory=list)


class ExposureScore(BaseModel):
    """The Exposure Score of an investigation at one point in time. Every calculation is a new
    score (history); `scoring_hash` ties it to the exact scoring.yaml that produced it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: UUID = Field(default_factory=uuid4)
    investigation_id: UUID
    total: float = Field(ge=0.0)
    total_max: float
    categories: list[CategoryScore]
    scoring_hash: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    scoring_version: int = Field(ge=1)
    computed_at: AwareDatetime
    is_synthetic: bool
    confidence: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="Mean confidence of what contributes (0 if nothing does). Informational.",
    )

    @property
    def contributions(self) -> list[Contribution]:
        return [c for category in self.categories for c in category.contributions]
