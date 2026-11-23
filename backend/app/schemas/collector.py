"""Collector administration DTOs. An API key is never a field of any response."""

from __future__ import annotations

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PositiveFloat,
    SecretStr,
    model_validator,
)

from app.domain.enums import CollectorRunStatus, FindingType, TargetType
from app.domain.rate_limit import RateLimit
from app.domain.records import CollectorRun

MAX_API_KEY_CHARS = 512


class ApiKeyStatus(BaseModel):
    """What is known about a collector's key: whether it exists, where, and its last digits."""

    configured: bool
    last4: str | None = None
    source: Literal["env", "db"] | None = None


class CollectorRead(BaseModel):
    name: str
    description: str
    version: str
    source: str
    supported_targets: list[TargetType]
    data_types: list[FindingType]
    requires_api_key: bool
    api_key_env: str | None
    enabled: bool
    timeout_seconds: float
    rate_limit: RateLimit
    api_key: ApiKeyStatus
    status: Literal["ready", "disabled", "missing_api_key"]
    is_synthetic: bool


class CollectorUpdate(BaseModel):
    """PATCH body. A field sent as `null` drops its override (back to collectors.yaml)."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    timeout_seconds: PositiveFloat | None = None
    rate_limit: RateLimit | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("send at least one of enabled, timeout_seconds, rate_limit")
        return self


class ApiKeyPut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: Annotated[SecretStr, Field(min_length=8, max_length=MAX_API_KEY_CHARS)]


class CollectorRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_id: UUID = Field(
        description=(
            "A target of the investigation to run on. It identifies the INVESTIGATION only: the "
            "run covers every target of that investigation the collector supports, not just this "
            "one (ADR-022)."
        )
    )


class CollectorRunRead(BaseModel):
    id: UUID
    investigation_id: UUID
    target_id: UUID
    collector: str
    status: CollectorRunStatus
    attempts: int
    duration_seconds: float
    findings_count: int
    error: str | None
    created_at: AwareDatetime
    is_synthetic: bool

    @classmethod
    def from_domain(cls, run: CollectorRun, *, is_synthetic: bool) -> CollectorRunRead:
        return cls(**run.model_dump(), is_synthetic=is_synthetic)
