"""Target DTOs. `TargetCreate` lives in `schemas.investigation` (Phase 2) and is reused."""

from __future__ import annotations

from uuid import UUID

from pydantic import AwareDatetime, BaseModel

from app.domain.enums import TargetType
from app.domain.target import Target, TargetSeeds
from app.schemas.investigation import TargetCreate


class TargetCreateRequest(TargetCreate):
    """POST /targets body: the target plus the investigation it belongs to."""

    investigation_id: UUID


class TargetRead(BaseModel):
    id: UUID
    investigation_id: UUID
    type: TargetType
    value: str
    seeds: TargetSeeds | None
    parent_target_id: UUID | None
    pivot_depth: int
    created_at: AwareDatetime
    is_synthetic: bool

    @classmethod
    def from_domain(cls, target: Target, *, is_synthetic: bool) -> TargetRead:
        return cls(
            id=target.id,
            investigation_id=target.investigation_id,
            type=target.type,
            value=target.value,
            seeds=target.seeds,
            parent_target_id=target.parent_target_id,
            pivot_depth=target.pivot_depth,
            created_at=target.created_at,
            is_synthetic=is_synthetic,
        )
