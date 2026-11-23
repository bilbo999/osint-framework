"""Audit log DTO (admin only)."""

from __future__ import annotations

from uuid import UUID

from pydantic import AwareDatetime, BaseModel, JsonValue

from app.domain.records import AuditEvent


class AuditRead(BaseModel):
    id: UUID
    investigation_id: UUID | None
    actor: str
    action: str
    entity_type: str | None
    entity_id: UUID | None
    details: dict[str, JsonValue]
    created_at: AwareDatetime

    @classmethod
    def from_domain(cls, event: AuditEvent) -> AuditRead:
        return cls(**event.model_dump())
