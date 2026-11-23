"""Evidence DTOs. `content` is only ever served by GET /evidence/{id} (size and privacy)."""

from __future__ import annotations

from uuid import UUID

from pydantic import AwareDatetime, BaseModel

from app.domain.evidence import Evidence, EvidenceKind


class EvidenceSummary(BaseModel):
    """Everything about an evidence except its (possibly large) raw content."""

    id: UUID
    investigation_id: UUID
    kind: EvidenceKind
    source: str
    collector: str
    source_url: str | None
    request_summary: str | None
    retrieved_at: AwareDatetime
    content_type: str
    sha256: str
    is_synthetic: bool

    @classmethod
    def from_domain(cls, evidence: Evidence) -> EvidenceSummary:
        return cls(**evidence.model_dump(exclude={"content"}))


class EvidenceRead(EvidenceSummary):
    content: str

    @classmethod
    def from_domain(cls, evidence: Evidence) -> EvidenceRead:
        return cls(**evidence.model_dump())
