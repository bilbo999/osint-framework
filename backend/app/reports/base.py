"""Contract the API needs from the report engine (the engine itself is a later phase).

While `app.state.report_renderer` is unset, POST /reports and GET /reports/{id}/download answer
501 (Not Implemented) instead of pretending to produce something.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.domain.records import Report


@dataclass(frozen=True, slots=True)
class ReportFile:
    content: bytes
    media_type: str
    filename: str


class ReportRenderer(Protocol):
    async def generate(
        self, investigation_id: UUID, report_format: str, title: str | None, *, actor: str
    ) -> Report:
        """Render and store a report; returns its metadata."""
        ...

    async def read(self, report: Report) -> ReportFile:
        """The stored file of `report`."""
        ...
