"""Minimal API DTOs for investigations (full CRUD endpoints arrive in Phase 8)."""

from __future__ import annotations

from typing import Annotated, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from app.domain.enums import CollectorRunStatus, InvestigationStatus, TargetType
from app.domain.records import Investigation
from app.domain.source import Slug
from app.domain.target import TargetSeeds, TargetValue


class InvestigationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    description: str | None = Field(default=None, max_length=4000)
    is_synthetic: bool = False


class InvestigationRead(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: UUID
    name: str
    description: str | None
    status: InvestigationStatus
    is_synthetic: bool
    created_at: AwareDatetime
    updated_at: AwareDatetime
    closed_at: AwareDatetime | None

    @classmethod
    def from_domain(cls, investigation: Investigation) -> InvestigationRead:
        return cls.model_validate(investigation)


class TargetCreate(BaseModel):
    """Input for adding a target. Value validation per type happens in the `Target` domain model."""

    model_config = ConfigDict(extra="forbid")

    type: TargetType
    value: TargetValue
    seeds: TargetSeeds | None = None


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class InvestigationUpdate(BaseModel):
    """PATCH body: only the fields sent change (an empty description clears it)."""

    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    description: str | None = Field(default=None, max_length=4000)

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if self.name is None and self.description is None:
            raise ValueError("send at least one of name, description")
        return self


class InvestigationDuplicate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = None


class ScanRequest(BaseModel):
    """`collectors` limits the run to those names; omitted = every enabled collector."""

    model_config = ConfigDict(extra="forbid")

    collectors: list[Slug] | None = Field(default=None, min_length=1, max_length=100)


class ScanAccepted(BaseModel):
    job_id: str
    investigation_id: UUID
    status: InvestigationStatus


class CollectorProgressRead(BaseModel):
    collector: str
    target_id: UUID
    status: CollectorRunStatus
    findings: int
    duration_seconds: float | None


class ProgressRead(BaseModel):
    investigation_id: UUID
    status: InvestigationStatus
    total: int
    finished: int
    collectors: list[CollectorProgressRead]
    is_synthetic: bool
