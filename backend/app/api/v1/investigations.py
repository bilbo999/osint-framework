"""Investigation lifecycle: CRUD, duplicate, close/reopen, scan, progress and full export."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Response, status

from app.api.deps import (
    CurrentUser,
    JobQueueDep,
    PageDep,
    RegistryDep,
    ResourcesDep,
    ServicesDep,
    UowDep,
    Writer,
    actor_of,
)
from app.domain.enums import CollectorRunStatus, Role
from app.schemas.common import ERROR_RESPONSES, Page
from app.schemas.investigation import (
    CollectorProgressRead,
    InvestigationCreate,
    InvestigationDuplicate,
    InvestigationRead,
    InvestigationUpdate,
    ProgressRead,
    ScanAccepted,
    ScanRequest,
)
from app.services.exports import InvestigationExport

router = APIRouter(prefix="/investigations", tags=["investigations"], responses=ERROR_RESPONSES)

#: Collector runs in these states are finished (the rest still counts as pending).
_FINISHED = frozenset(CollectorRunStatus) - {CollectorRunStatus.PENDING, CollectorRunStatus.RUNNING}


@router.get("", response_model=Page[InvestigationRead])
async def list_investigations(
    user: CurrentUser, uow: UowDep, page: PageDep
) -> Page[InvestigationRead]:
    """Analysts see their own investigations; admins and viewers see all."""
    owner = user.id if user.role is Role.ANALYST else None
    items, total = await uow.investigations.list_page(
        owner_id=owner, limit=page.limit, offset=page.offset
    )
    return Page(
        items=[InvestigationRead.from_domain(i) for i in items],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post("", response_model=InvestigationRead, status_code=status.HTTP_201_CREATED)
async def create_investigation(
    body: InvestigationCreate, user: Writer, services: ServicesDep
) -> InvestigationRead:
    return await services.investigations.create(
        body.name,
        body.description,
        body.is_synthetic,
        owner_id=user.id,
        actor=actor_of(user),
    )


@router.get("/{investigation_id}", response_model=InvestigationRead)
async def get_investigation(investigation_id: UUID, resources: ResourcesDep) -> InvestigationRead:
    return InvestigationRead.from_domain(await resources.investigation(investigation_id))


@router.patch("/{investigation_id}", response_model=InvestigationRead)
async def update_investigation(
    investigation_id: UUID,
    body: InvestigationUpdate,
    user: Writer,
    resources: ResourcesDep,
    services: ServicesDep,
) -> InvestigationRead:
    await resources.investigation(investigation_id, write=True)
    return await services.investigations.update(
        investigation_id, name=body.name, description=body.description, actor=actor_of(user)
    )


@router.delete("/{investigation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_investigation(
    investigation_id: UUID, user: Writer, resources: ResourcesDep, services: ServicesDep
) -> Response:
    """Deletes the investigation with its targets, findings, evidence, entities, relationships,
    scores and reports, and queues the removal of its graph projection."""
    await resources.investigation(investigation_id, write=True)
    await services.investigations.delete(investigation_id, actor=actor_of(user))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{investigation_id}/duplicate",
    response_model=InvestigationRead,
    status_code=status.HTTP_201_CREATED,
)
async def duplicate_investigation(
    investigation_id: UUID,
    user: Writer,
    resources: ResourcesDep,
    services: ServicesDep,
    body: InvestigationDuplicate | None = None,
) -> InvestigationRead:
    """Copies the investigation and its targets (not its findings)."""
    source = await resources.investigation(investigation_id, write=True)
    name = body.name if body and body.name else f"{source.name} (copy)"[:200]
    return await services.investigations.duplicate(
        investigation_id, name, owner_id=user.id, actor=actor_of(user)
    )


@router.post("/{investigation_id}/close", response_model=InvestigationRead)
async def close_investigation(
    investigation_id: UUID, user: Writer, resources: ResourcesDep, services: ServicesDep
) -> InvestigationRead:
    await resources.investigation(investigation_id, write=True)
    await services.investigations.close(investigation_id, actor=actor_of(user))
    return await services.investigations.get(investigation_id)


@router.post("/{investigation_id}/reopen", response_model=InvestigationRead)
async def reopen_investigation(
    investigation_id: UUID, user: Writer, resources: ResourcesDep, services: ServicesDep
) -> InvestigationRead:
    await resources.investigation(investigation_id, write=True)
    await services.investigations.reopen(investigation_id, actor=actor_of(user))
    return await services.investigations.get(investigation_id)


@router.post(
    "/{investigation_id}/scan",
    response_model=ScanAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
async def scan_investigation(
    investigation_id: UUID,
    user: Writer,
    resources: ResourcesDep,
    services: ServicesDep,
    queue: JobQueueDep,
    registry: RegistryDep,
    body: ScanRequest | None = None,
) -> ScanAccepted:
    """Queues the run (all enabled collectors, or only `collectors`). Follow it at `/progress`."""
    await resources.investigation(investigation_id, write=True, open_=True)
    job_id = await services.investigations.request_scan(
        investigation_id,
        queue,
        collectors=body.collectors if body else None,
        known_collectors=registry.names(),
        enabled_collectors=await services.collectors.enabled_targets(),
        actor=actor_of(user),
    )
    current = await services.investigations.get(investigation_id)
    return ScanAccepted(job_id=job_id, investigation_id=investigation_id, status=current.status)


@router.get("/{investigation_id}/progress", response_model=ProgressRead)
async def investigation_progress(
    investigation_id: UUID, resources: ResourcesDep, services: ServicesDep
) -> ProgressRead:
    investigation = await resources.investigation(investigation_id)
    entries = await services.progress.progress(investigation_id)
    return ProgressRead(
        investigation_id=investigation_id,
        status=investigation.status,
        total=len(entries),
        finished=sum(1 for e in entries if e.status in _FINISHED),
        collectors=[
            CollectorProgressRead(
                collector=e.collector,
                target_id=e.target_id,
                status=e.status,
                findings=e.findings,
                duration_seconds=e.duration_seconds,
            )
            for e in entries
        ],
        is_synthetic=investigation.is_synthetic,
    )


@router.get("/{investigation_id}/export", response_model=InvestigationExport)
async def export_investigation(
    investigation_id: UUID, user: CurrentUser, resources: ResourcesDep, services: ServicesDep
) -> InvestigationExport:
    """Everything the investigation holds, as JSON (raw evidence only if the config allows it)."""
    await resources.investigation(investigation_id)
    return await services.exports.export(investigation_id, actor=actor_of(user))
