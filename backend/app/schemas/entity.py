"""Entity DTO."""

from __future__ import annotations

from uuid import UUID

from pydantic import AwareDatetime, BaseModel, JsonValue

from app.domain.enums import EntityType
from app.domain.records import Entity


class EntityRead(BaseModel):
    id: UUID
    investigation_id: UUID
    type: EntityType
    normalized_value: str
    display_name: str | None
    confidence: float
    attributes: dict[str, JsonValue]
    finding_ids: list[UUID]
    sources: list[str]
    corroborated_by: dict[str, list[UUID]]
    is_synthetic: bool
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @classmethod
    def from_domain(cls, entity: Entity) -> EntityRead:
        return cls(**entity.model_dump())
