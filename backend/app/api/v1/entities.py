"""Entities resolved from the findings."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from app.api.deps import PageDep, ResourcesDep, UowDep
from app.domain.enums import EntityType
from app.schemas.common import ERROR_RESPONSES, Page
from app.schemas.entity import EntityRead
from app.services.errors import ResourceNotFoundError

router = APIRouter(prefix="/entities", tags=["entities"], responses=ERROR_RESPONSES)


@router.get("", response_model=Page[EntityRead])
async def list_entities(
    investigation_id: UUID,
    resources: ResourcesDep,
    uow: UowDep,
    page: PageDep,
    type: Annotated[list[EntityType] | None, Query()] = None,
) -> Page[EntityRead]:
    await resources.investigation(investigation_id)
    entities, total = await uow.entities.search(
        investigation_id,
        types=set(type) if type else None,
        limit=page.limit,
        offset=page.offset,
    )
    return Page(
        items=[EntityRead.from_domain(e) for e in entities],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/{entity_id}", response_model=EntityRead)
async def get_entity(entity_id: UUID, resources: ResourcesDep, uow: UowDep) -> EntityRead:
    entity = await uow.entities.get(entity_id)
    if entity is None:
        raise ResourceNotFoundError("entity", entity_id)
    await resources.investigation(entity.investigation_id)
    return EntityRead.from_domain(entity)
