"""Report DTOs (rendering arrives with the report engine; the API only exposes the contract)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints

from app.domain.records import Report

ReportTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


class ReportCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    investigation_id: UUID
    format: Annotated[str, StringConstraints(pattern=r"^(html|json|csv|pdf)$")]
    title: ReportTitle | None = None


class ReportRead(BaseModel):
    id: UUID
    investigation_id: UUID
    format: str
    title: str
    sha256: str | None
    is_synthetic: bool
    created_at: AwareDatetime
    available: bool

    @classmethod
    def from_domain(cls, report: Report) -> ReportRead:
        return cls(
            id=report.id,
            investigation_id=report.investigation_id,
            format=report.format,
            title=report.title,
            sha256=report.sha256,
            is_synthetic=report.is_synthetic,
            created_at=report.created_at,
            available=report.file_path is not None,
        )
