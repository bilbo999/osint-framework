"""Full JSON export of one investigation (GET /investigations/{id}/export).

Everything the investigation holds, with provenance: targets, findings (confidence factors and
severity included), evidence, entities, relationships, collector runs and the latest Exposure
Score. Raw evidence content is included only when `reports.include_raw_evidence` is true.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel

from app.core.config import ReportsSection
from app.db.uow import UnitOfWork
from app.domain.records import AuditEvent
from app.domain.score import ExposureScore
from app.schemas.collector import CollectorRunRead
from app.schemas.entity import EntityRead
from app.schemas.evidence import EvidenceRead, EvidenceSummary
from app.schemas.finding import FindingRead
from app.schemas.investigation import InvestigationRead
from app.schemas.relationship import RelationshipRead
from app.schemas.target import TargetRead
from app.services.errors import InvestigationNotFoundError

EXPORT_ACTION = "investigation.exported"
EXPORT_SCHEMA_VERSION: Literal["1"] = "1"
_PAGE = 1000


def _utc_now() -> datetime:
    return datetime.now(UTC)


class InvestigationExport(BaseModel):
    schema_version: Literal["1"] = EXPORT_SCHEMA_VERSION
    generated_at: AwareDatetime
    is_synthetic: bool
    includes_raw_evidence: bool
    investigation: InvestigationRead
    targets: list[TargetRead]
    findings: list[FindingRead]
    evidence: list[EvidenceRead | EvidenceSummary]
    entities: list[EntityRead]
    relationships: list[RelationshipRead]
    collector_runs: list[CollectorRunRead]
    exposure_score: ExposureScore | None


class ExportService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        reports: ReportsSection,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._uow_factory = uow_factory
        self._reports = reports
        self._clock = clock

    async def export(self, investigation_id: UUID, *, actor: str = "system") -> InvestigationExport:
        raw = self._reports.include_raw_evidence
        async with self._uow_factory() as uow:
            investigation = await uow.investigations.get(investigation_id)
            if investigation is None:
                raise InvestigationNotFoundError(investigation_id)
            targets = await uow.targets.list_by_investigation(investigation_id)
            findings = await uow.findings.list_all(investigation_id)
            scoring = await uow.findings.list_scoring(investigation_id)
            evidence = []
            offset = 0
            while True:
                page = await uow.evidence.list_by_investigation(
                    investigation_id, limit=_PAGE, offset=offset
                )
                evidence.extend(page)
                if len(page) < _PAGE:
                    break
                offset += _PAGE
            # Synthetic if the investigation says so or any data in it came from a synthetic source.
            synthetic = investigation.is_synthetic or any(f.is_synthetic for f in findings)
            entities = await uow.entities.list_all(investigation_id)
            relationships = await uow.relationships.list_all(investigation_id)
            runs = await uow.collector_runs.list_by_investigation(investigation_id)
            exposure = await uow.scores.latest_exposure(investigation_id)
            now = self._clock()
            await uow.audit.add(
                AuditEvent(
                    investigation_id=investigation_id,
                    actor=actor,
                    action=EXPORT_ACTION,
                    entity_type="investigation",
                    entity_id=investigation_id,
                    created_at=now,
                )
            )
            await uow.commit()
        evidence_items: list[EvidenceRead | EvidenceSummary] = [
            EvidenceRead.from_domain(e) if raw else EvidenceSummary.from_domain(e) for e in evidence
        ]
        return InvestigationExport(
            generated_at=now,
            is_synthetic=synthetic,
            includes_raw_evidence=raw,
            investigation=InvestigationRead.from_domain(investigation),
            targets=[TargetRead.from_domain(t, is_synthetic=synthetic) for t in targets],
            findings=[FindingRead.from_domain(f, scoring.get(f.id)) for f in findings],
            evidence=evidence_items,
            entities=[EntityRead.from_domain(e) for e in entities],
            relationships=[
                RelationshipRead.from_domain(r, is_synthetic=synthetic) for r in relationships
            ],
            collector_runs=[CollectorRunRead.from_domain(r, is_synthetic=synthetic) for r in runs],
            exposure_score=exposure,
        )
