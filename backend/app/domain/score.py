"""Score contracts (Phase 7): explainable confidence and Exposure Score. Pure data, no I/O.

Exposure and Confidence are different concepts (SPECS.md §12): exposure says *how much* is
publicly visible, confidence says *how sure* we are about one finding. Neither stands in for
the other; `ExposureScore.confidence` is only the evidence base reported next to the score.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.domain.enums import CoverageStatus, FindingType, ProvenanceKind, Severity

ScaleVersion = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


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


class ContributionSnapshot(BaseModel):
    """What a contribution rested on WHEN it was computed (ADR-029 (9)). Confidences are
    recomputed on every run and relationships can be retracted, so without this copy an old score
    could not be explained or recomputed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    confidence: float = Field(ge=0.0, le=1.0)
    breakdown: ConfidenceBreakdown | None = Field(
        default=None, description="The confidence breakdown stored at the time (None if absent)."
    )
    multiplier: float = Field(ge=0.0, description="exposure.provenance_multipliers[kind] used.")
    subject_kind: Literal["finding", "relationship"]
    subject_type: str = Field(description="Finding type or relationship type.")
    normalized_value: str | None = Field(
        default=None, description="Normalized value of the finding (None for relationships)."
    )
    subject: str | None = Field(
        default=None,
        description="Who the exposure is about: relation hint, target, or the linked entities.",
    )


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
    snapshot: ContributionSnapshot | None = Field(
        default=None, description="Inputs at computation time (None in scores before ADR-029)."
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


class RuleCoverage(BaseModel):
    """Whether a rule could score in this investigation and the most it could add (ADR-029)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rule_id: str
    attainable: bool
    rule_max: float = Field(ge=0.0, description="points x max_occurrences.")


class CategoryScore(BaseModel):
    """One of the seven categories. `score` is raw (saturated at max_points); `normalized` is
    score / attainable_max. The coverage fields are None only in scores stored before ADR-029."""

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
    attainable_max: float | None = Field(
        default=None, ge=0.0, description="What the collectors that succeeded could reach."
    )
    coverage: float | None = Field(
        default=None, ge=0.0, le=1.0, description="attainable_max / max_points."
    )
    coverage_status: CoverageStatus | None = None
    normalized: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="score / attainable_max; None when not evaluated (not measured is not 0).",
    )
    rules: list[RuleCoverage] = Field(default_factory=list)

    @property
    def is_legacy(self) -> bool:
        return self.coverage_status is None

    @model_validator(mode="after")
    def _coverage_is_consistent(self) -> Self:
        if self.coverage_status is None:
            if (self.attainable_max, self.coverage, self.normalized) != (None, None, None):
                raise ValueError(f"category {self.name}: coverage fields without coverage_status")
            return self
        if self.attainable_max is None or self.coverage is None:
            raise ValueError(f"category {self.name}: coverage_status needs attainable_max/coverage")
        not_evaluated = self.coverage_status is CoverageStatus.NOT_EVALUATED
        if (self.normalized is None) != not_evaluated:
            raise ValueError(f"category {self.name}: normalized is None only when not evaluated")
        return self


class ScaleBasis(BaseModel):
    """What the scale of a score was built from besides scoring.yaml (ADR-029 (9), (10))."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    formula_version: int = Field(ge=1)
    active_collectors: dict[str, list[FindingType]] = Field(
        description="Collector -> discoverable types, sorted (only collectors that succeeded)."
    )
    correlation_active: bool
    extra_attainable_rules: list[str] = Field(
        default_factory=list,
        description="Rules only attainable because something scored in them (union rule).",
    )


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
    # ---- ADR-029: None only in a score stored before the normalized scale existed (history)
    normalized_total: float | None = Field(
        default=None, ge=0.0, le=100.0, description="total / attainable_max x 100."
    )
    attainable_max: float | None = Field(default=None, gt=0.0)
    coverage: float | None = Field(
        default=None, gt=0.0, le=1.0, description="attainable_max / total_max."
    )
    scale_version: ScaleVersion | None = Field(
        default=None, description="Two scores are comparable only with the same scale_version."
    )
    reference_at: AwareDatetime | None = Field(
        default=None, description="The single instant used for freshness and for the score."
    )
    scale_basis: ScaleBasis | None = None

    @property
    def is_legacy_scale(self) -> bool:
        return self.scale_version is None

    @model_validator(mode="after")
    def _scale_is_consistent(self) -> Self:
        fields = (
            self.normalized_total,
            self.attainable_max,
            self.coverage,
            self.scale_version,
            self.reference_at,
            self.scale_basis,
        )
        if self.scale_version is None:
            if any(value is not None for value in fields):
                raise ValueError("a score without scale_version cannot carry normalized fields")
            if any(not c.is_legacy for c in self.categories):
                raise ValueError("a score without scale_version has legacy categories only")
            return self
        if any(value is None for value in fields):
            raise ValueError("a normalized score needs every ADR-029 field")
        if any(c.is_legacy for c in self.categories):
            raise ValueError("every category of a normalized score has a coverage status")
        return self

    @property
    def contributions(self) -> list[Contribution]:
        return [c for category in self.categories for c in category.contributions]
