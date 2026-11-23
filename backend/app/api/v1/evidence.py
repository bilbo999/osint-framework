"""Evidence: the raw material a finding was extracted from."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter

from app.api.deps import ResourcesDep, UowDep
from app.schemas.common import ERROR_RESPONSES
from app.schemas.evidence import EvidenceRead
from app.services.errors import ResourceNotFoundError

router = APIRouter(prefix="/evidence", tags=["evidence"], responses=ERROR_RESPONSES)


@router.get("/{evidence_id}", response_model=EvidenceRead)
async def get_evidence(evidence_id: UUID, resources: ResourcesDep, uow: UowDep) -> EvidenceRead:
    """The only endpoint that serves `content` (it can be large and may hold personal data)."""
    evidence = await uow.evidence.get(evidence_id)
    if evidence is None:
        raise ResourceNotFoundError("evidence", evidence_id)
    await resources.investigation(evidence.investigation_id)
    return EvidenceRead.from_domain(evidence)
