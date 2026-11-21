"""Entities, relationships, match scores and conflicts produced by Phase 5.

Pure contracts (no I/O). Ids are *deterministic* (uuid5 over the natural key): running the
correlation twice over the same findings yields the same ids, which is what makes it idempotent.
"""

from __future__ import annotations

from typing import Annotated, Self
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator

from app.domain.enums import EntityType, ProvenanceKind, RelationType

_NAMESPACE = uuid5(NAMESPACE_URL, "https://osint-framework.invalid/correlation")

CORRELATION_ACTOR = "correlation"
COLLECTOR_ACTOR_PREFIX = "collector:"
MATCH_SCORE_KEY = "match_score"

NonEmpty = Annotated[str, StringConstraints(min_length=1, max_length=4096)]


def entity_id(
    investigation_id: UUID,
    entity_type: EntityType,
    normalized_value: str,
    *,
    source: str | None = None,
    synthetic: bool = False,
) -> UUID:
    """Natural key of an entity. `source` is only set for never-auto-merge types (one entity
    per reporting source); `synthetic` keeps demo and real data from ever sharing an entity."""
    parts = [
        str(investigation_id),
        entity_type.value,
        normalized_value,
        source or "",
        str(synthetic),
    ]
    return uuid5(_NAMESPACE, "entity|" + "|".join(parts))


def relationship_id(
    investigation_id: UUID, source_entity_id: UUID, target_entity_id: UUID, rel_type: RelationType
) -> UUID:
    """Same natural key as the unique `edge` constraint of the relationships table."""
    parts = [str(investigation_id), str(source_entity_id), str(target_entity_id), rel_type.value]
    return uuid5(_NAMESPACE, "relationship|" + "|".join(parts))


def conflict_id(investigation_id: UUID, entity_id_: UUID, attribute: str) -> UUID:
    return uuid5(_NAMESPACE, f"conflict|{investigation_id}|{entity_id_}|{attribute}")


class Entity(BaseModel):
    """A node of the investigation: one or more findings that name the same thing.

    `finding_ids` are the findings that *are* this entity; `attributes[finding_type]` lists the
    findings that describe it (never a bare value without its findings, CLAUDE.md rule 8). The
    reserved key `relation_hint_subject` lists findings that merely named it as the subject
    of a relation (the entity was implied, not observed on its own).
    """

    model_config = ConfigDict(extra="forbid")

    id: UUID
    investigation_id: UUID
    type: EntityType
    normalized_value: NonEmpty
    display_value: NonEmpty
    finding_ids: list[UUID] = Field(default_factory=list)
    attributes: dict[str, list[UUID]] = Field(default_factory=dict)
    sources: set[str] = Field(default_factory=set)
    is_synthetic: bool = False


class RelationshipEvidence(BaseModel):
    """One finding that supports a relationship, with the role it plays and its weight."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    finding_id: UUID
    role: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z_]{0,31}$")]
    weight: float = Field(ge=0.0, le=1.0)


class Relationship(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    investigation_id: UUID
    type: RelationType
    source_entity_id: UUID
    target_entity_id: UUID
    confidence: float = Field(ge=0.0, le=1.0)
    provenance_kind: ProvenanceKind
    evidence: list[RelationshipEvidence] = Field(min_length=1)
    created_by: Annotated[
        str, StringConstraints(pattern=r"^(correlation|collector:[a-z0-9][a-z0-9_.-]{1,63})$")
    ]
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check(self) -> Self:
        by_correlation = self.created_by == CORRELATION_ACTOR
        if self.source_entity_id == self.target_entity_id:
            raise ValueError("a relationship cannot link an entity to itself")
        if by_correlation and self.provenance_kind is ProvenanceKind.OBSERVED:
            raise ValueError("relationships computed by the correlation are never OBSERVED")
        if not by_correlation and self.provenance_kind not in {
            ProvenanceKind.OBSERVED,
            ProvenanceKind.DERIVED,
        }:
            raise ValueError("collector relationships can only be OBSERVED or DERIVED")
        if self.type is RelationType.POSSIBLY_SAME_AS:
            if self.provenance_kind is not ProvenanceKind.CORRELATED:
                raise ValueError("POSSIBLY_SAME_AS is always CORRELATED")
            if MATCH_SCORE_KEY not in self.metadata:
                raise ValueError("POSSIBLY_SAME_AS must carry its full match_score in metadata")
        inferred = self.provenance_kind in {ProvenanceKind.CORRELATED, ProvenanceKind.INFERRED}
        if inferred and not by_correlation:
            raise ValueError("only the correlation can create CORRELATED/INFERRED relations")
        return self


class MatchScore(BaseModel):
    """Why two entities look alike: every feature, the weights used, and the weighted sum."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    left: UUID
    right: UUID
    features: dict[str, float]
    weights: dict[str, float]
    score: float = Field(ge=0.0, le=1.0)

    def explanation(self) -> dict[str, JsonValue]:
        return {
            "features": dict(self.features),
            "weights": dict(self.weights),
            "score": self.score,
        }


class Conflict(BaseModel):
    """Several sources disagree on a functional attribute. Nothing is discarded."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    investigation_id: UUID
    entity_id: UUID
    attribute: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    values: dict[str, list[UUID]] = Field(
        description="Each distinct value and the findings that reported it."
    )

    @model_validator(mode="after")
    def _check(self) -> Self:
        if len(self.values) < 2:
            raise ValueError("a conflict needs at least two distinct values")
        if any(not ids for ids in self.values.values()):
            raise ValueError("every conflicting value needs at least one finding")
        return self

    @property
    def finding_ids(self) -> list[UUID]:
        return [fid for ids in self.values.values() for fid in ids]
