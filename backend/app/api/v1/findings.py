"""Findings with their explainable confidence."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from app.api.deps import PageDep, ResourcesDep, UowDep
from app.domain.enums import FindingType, ProvenanceKind
from app.schemas.common import ERROR_RESPONSES, Page
from app.schemas.evidence import EvidenceSummary
from app.schemas.finding import FindingDetail, FindingRead
from app.services.errors import ResourceNotFoundError

router = APIRouter(prefix="/findings", tags=["findings"], responses=ERROR_RESPONSES)

SourceName = Annotated[str, Query(pattern=r"^[a-z0-9][a-z0-9_.-]{1,63}$")]


@router.get("", response_model=Page[FindingRead])
async def list_findings(
    investigation_id: UUID,
    resources: ResourcesDep,
    uow: UowDep,
    page: PageDep,
    type: Annotated[list[FindingType] | None, Query()] = None,
    min_confidence: Annotated[float, Query(ge=0.0, le=1.0)] = 0.0,
    provenance: ProvenanceKind | None = None,
    source: SourceName | None = None,
) -> Page[FindingRead]:
    """Findings of an investigation. `is_inference` marks CORRELATED/INFERRED ones: never facts."""
    await resources.investigation(investigation_id)
    findings, total = await uow.findings.search(
        investigation_id,
        types=set(type) if type else None,
        min_confidence=min_confidence,
        provenance=provenance,
        source=source,
        limit=page.limit,
        offset=page.offset,
    )
    scoring = await uow.findings.scoring_for([f.id for f in findings])
    return Page(
        items=[FindingRead.from_domain(f, scoring.get(f.id)) for f in findings],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/{finding_id}", response_model=FindingDetail)
async def get_finding(finding_id: UUID, resources: ResourcesDep, uow: UowDep) -> FindingDetail:
    finding = await uow.findings.get(finding_id)
    if finding is None:
        raise ResourceNotFoundError("finding", finding_id)
    await resources.investigation(finding.investigation_id)
    scoring = (await uow.findings.scoring_for([finding_id])).get(finding_id)
    evidence = await uow.evidence.get(finding.evidence_id) if finding.evidence_id else None
    return FindingDetail.build(
        finding, scoring, EvidenceSummary.from_domain(evidence) if evidence else None
    )
