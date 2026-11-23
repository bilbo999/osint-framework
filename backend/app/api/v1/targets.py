"""Targets of an investigation."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Response, status

from app.api.deps import PageDep, ResourcesDep, ServicesDep, UowDep, Writer, actor_of
from app.domain.target import Target
from app.schemas.common import ERROR_RESPONSES, Page
from app.schemas.target import TargetCreateRequest, TargetRead
from app.services.errors import ResourceNotFoundError

router = APIRouter(prefix="/targets", tags=["targets"], responses=ERROR_RESPONSES)


@router.get("", response_model=Page[TargetRead])
async def list_targets(
    investigation_id: UUID, resources: ResourcesDep, uow: UowDep, page: PageDep
) -> Page[TargetRead]:
    investigation = await resources.investigation(investigation_id)
    targets = await uow.targets.list_by_investigation(investigation_id)
    window = targets[page.offset : page.offset + page.limit]
    return Page(
        items=[TargetRead.from_domain(t, is_synthetic=investigation.is_synthetic) for t in window],
        total=len(targets),
        limit=page.limit,
        offset=page.offset,
    )


@router.post("", response_model=TargetRead, status_code=status.HTTP_201_CREATED)
async def create_target(
    body: TargetCreateRequest, user: Writer, resources: ResourcesDep, services: ServicesDep
) -> TargetRead:
    """Validates the value for its type (domain, IP, e-mail, phone, ...) before storing it."""
    investigation = await resources.investigation(body.investigation_id, write=True, open_=True)
    # Building the domain object validates type/value; an invalid one is a 422 problem.
    Target(
        investigation_id=body.investigation_id, type=body.type, value=body.value, seeds=body.seeds
    )
    created = await services.investigations.add_target(
        body.investigation_id, body, actor=actor_of(user)
    )
    return TargetRead.from_domain(created, is_synthetic=investigation.is_synthetic)


async def _target(target_id: UUID, uow: UowDep) -> Target:
    target = await uow.targets.get(target_id)
    if target is None:
        raise ResourceNotFoundError("target", target_id)
    return target


@router.get("/{target_id}", response_model=TargetRead)
async def get_target(target_id: UUID, resources: ResourcesDep, uow: UowDep) -> TargetRead:
    target = await _target(target_id, uow)
    investigation = await resources.investigation(target.investigation_id)
    return TargetRead.from_domain(target, is_synthetic=investigation.is_synthetic)


@router.delete("/{target_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_target(
    target_id: UUID, user: Writer, resources: ResourcesDep, uow: UowDep, services: ServicesDep
) -> Response:
    target = await _target(target_id, uow)
    await resources.investigation(target.investigation_id, write=True, open_=True)
    await services.investigations.remove_target(
        target.investigation_id, target_id, actor=actor_of(user)
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
