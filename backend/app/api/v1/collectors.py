"""Collector administration (admin) and runs. API keys are write-only."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, status

from app.api.deps import (
    Admin,
    CurrentUser,
    JobQueueDep,
    PageDep,
    ResourcesDep,
    ServicesDep,
    UowDep,
    Writer,
    actor_of,
)
from app.domain.errors import ResourceNotFoundError
from app.schemas.collector import (
    ApiKeyPut,
    CollectorRead,
    CollectorRunRead,
    CollectorRunRequest,
    CollectorUpdate,
)
from app.schemas.common import ERROR_RESPONSES, Page
from app.schemas.investigation import ScanAccepted

router = APIRouter(prefix="/collectors", tags=["collectors"], responses=ERROR_RESPONSES)


@router.get("", response_model=list[CollectorRead])
async def list_collectors(_user: CurrentUser, services: ServicesDep) -> list[CollectorRead]:
    """Every registered collector with its effective settings (yaml + admin overrides)."""
    return await services.collectors.list_all()


# Declared before "/{name}" so that "runs" is not read as a collector name.
@router.get("/runs", response_model=Page[CollectorRunRead])
async def list_runs(
    investigation_id: UUID, resources: ResourcesDep, uow: UowDep, page: PageDep
) -> Page[CollectorRunRead]:
    investigation = await resources.investigation(investigation_id)
    runs = await uow.collector_runs.list_by_investigation(investigation_id)
    window = runs[page.offset : page.offset + page.limit]
    return Page(
        items=[
            CollectorRunRead.from_domain(r, is_synthetic=investigation.is_synthetic) for r in window
        ],
        total=len(runs),
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/{name}", response_model=CollectorRead)
async def get_collector(name: str, _user: CurrentUser, services: ServicesDep) -> CollectorRead:
    return await services.collectors.get(name)


@router.patch("/{name}", response_model=CollectorRead)
async def update_collector(
    name: str, body: CollectorUpdate, admin: Admin, services: ServicesDep
) -> CollectorRead:
    """Enable/disable or change the timeout / rate limit. Takes effect on the next run."""
    return await services.collectors.update(name, body, actor=actor_of(admin))


@router.put("/{name}/api-key", response_model=CollectorRead)
async def put_api_key(
    name: str, body: ApiKeyPut, admin: Admin, services: ServicesDep
) -> CollectorRead:
    """Stores the key encrypted. It is never returned: only `{configured, last4, source}`."""
    return await services.collectors.set_api_key(name, body.api_key, actor=actor_of(admin))


@router.delete("/{name}/api-key", response_model=CollectorRead)
async def delete_api_key(name: str, admin: Admin, services: ServicesDep) -> CollectorRead:
    """Removes the key saved from the UI (one from the environment cannot be removed here)."""
    return await services.collectors.delete_api_key(name, actor=actor_of(admin))


@router.post(
    "/{name}/run",
    response_model=ScanAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run one collector over an investigation",
    description=(
        "Queues a run of ONE collector over the investigation that owns `target_id`.\n\n"
        "**Scope: the whole investigation.** `target_id` only says which investigation to run; "
        "the collector then runs on EVERY target of that investigation it supports (including "
        "pivot targets), not just on `target_id`. To limit the scope, add the targets to a "
        "separate investigation.\n\n"
        "Refused with 422 if the collector is disabled or supports none of the investigation's "
        "targets (nothing changes), and with 409 if the investigation is already queued or "
        "running."
    ),
)
async def run_collector(
    name: str,
    body: CollectorRunRequest,
    user: Writer,
    resources: ResourcesDep,
    uow: UowDep,
    services: ServicesDep,
    queue: JobQueueDep,
) -> ScanAccepted:
    await services.collectors.get(name)
    target = await uow.targets.get(body.target_id)
    if target is None:
        raise ResourceNotFoundError("target", body.target_id)
    await resources.investigation(target.investigation_id, write=True, open_=True)
    known = [c.name for c in await services.collectors.list_all()]
    job_id = await services.investigations.request_scan(
        target.investigation_id,
        queue,
        collectors=[name],
        known_collectors=known,
        enabled_collectors=await services.collectors.enabled_targets(),
        actor=actor_of(user),
    )
    current = await services.investigations.get(target.investigation_id)
    return ScanAccepted(
        job_id=job_id, investigation_id=target.investigation_id, status=current.status
    )
