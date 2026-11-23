"""Relationship DTO. CORRELATED/INFERRED relations are flagged `is_inference` (never a fact)."""

from __future__ import annotations

from uuid import UUID

from pydantic import AwareDatetime, BaseModel, JsonValue

from app.domain.entity import RelationshipEvidence
from app.domain.enums import ProvenanceKind, RelationType
from app.domain.records import Relationship


class RelationshipRead(BaseModel):
    id: UUID
    investigation_id: UUID
    source_entity_id: UUID
    target_entity_id: UUID
    type: RelationType
    confidence: float
    provenance_kind: ProvenanceKind
    is_inference: bool
    finding_ids: list[UUID]
    evidence: list[RelationshipEvidence]
    created_by: str
    metadata: dict[str, JsonValue]
    created_at: AwareDatetime
    is_synthetic: bool

    @classmethod
    def from_domain(cls, relationship: Relationship, *, is_synthetic: bool) -> RelationshipRead:
        return cls(
            **relationship.model_dump(),
            is_inference=relationship.provenance_kind
            in {ProvenanceKind.CORRELATED, ProvenanceKind.INFERRED},
            is_synthetic=is_synthetic,
        )
