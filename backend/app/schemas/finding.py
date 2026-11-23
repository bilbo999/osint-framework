"""Finding DTOs: the stored finding plus its explainable confidence and severity."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, JsonValue

from app.domain.enums import FindingType, ProvenanceKind, Severity
from app.domain.finding import Finding, NormalizationStep, RelationHint
from app.domain.score import ConfidenceBreakdown, FindingScoring
from app.schemas.evidence import EvidenceSummary


class FindingRead(BaseModel):
    id: UUID
    investigation_id: UUID
    target_id: UUID | None
    type: FindingType
    value: str
    normalized_value: str
    raw_value: JsonValue
    normalization_steps: list[NormalizationStep]
    source: str
    source_url: str | None
    collector: str
    timestamp: AwareDatetime
    confidence: float
    confidence_factors: ConfidenceBreakdown | None
    severity: Severity | None
    provenance_kind: ProvenanceKind
    is_fact: bool
    is_inference: bool
    derived_from: list[UUID]
    evidence_id: UUID | None
    relation_hint: RelationHint | None
    metadata: dict[str, JsonValue]
    is_synthetic: bool

    @classmethod
    def from_domain(cls, finding: Finding, scoring: FindingScoring | None = None) -> FindingRead:
        return cls(**cls._fields(finding, scoring))

    @staticmethod
    def _fields(finding: Finding, scoring: FindingScoring | None) -> dict[str, Any]:
        return {
            "id": finding.id,
            "investigation_id": finding.investigation_id,
            "target_id": finding.target_id,
            "type": finding.type,
            "value": finding.value,
            "normalized_value": finding.normalized_value,
            "raw_value": finding.raw_value,
            "normalization_steps": finding.normalization_steps,
            "source": finding.source,
            "source_url": finding.source_url,
            "collector": finding.collector,
            "timestamp": finding.timestamp,
            "confidence": scoring.confidence if scoring else finding.confidence,
            "confidence_factors": scoring.breakdown if scoring else None,
            "severity": scoring.severity if scoring else None,
            "provenance_kind": finding.provenance_kind,
            "is_fact": finding.is_fact,
            "is_inference": not finding.is_fact,
            "derived_from": finding.derived_from,
            "evidence_id": finding.evidence_id,
            "relation_hint": finding.relation_hint,
            "metadata": finding.metadata,
            "is_synthetic": finding.is_synthetic,
        }


class FindingDetail(FindingRead):
    """GET /findings/{id}: adds the evidence metadata (its content is at /evidence/{id})."""

    evidence: EvidenceSummary | None = None

    @classmethod
    def build(
        cls,
        finding: Finding,
        scoring: FindingScoring | None,
        evidence: EvidenceSummary | None,
    ) -> FindingDetail:
        return cls(**cls._fields(finding, scoring), evidence=evidence)
