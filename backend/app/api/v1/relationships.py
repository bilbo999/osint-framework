"""Relationships between entities (CORRELATED/INFERRED ones are flagged `is_inference`)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from app.api.deps import PageDep, ResourcesDep, UowDep
from app.domain.enums import RelationType
from app.schemas.common import ERROR_RESPONSES, Page
from app.schemas.relationship import RelationshipRead
from app.services.errors import ResourceNotFoundError

router = APIRouter(prefix="/relationships", tags=["relationships"], responses=ERROR_RESPONSES)


@router.get("", response_model=Page[RelationshipRead])
async def list_relationships(
    investigation_id: UUID,
    resources: ResourcesDep,
    uow: UowDep,
    page: PageDep,
    type: Annotated[list[RelationType] | None, Query()] = None,
    min_confidence: Annotated[float, Query(ge=0.0, le=1.0)] = 0.0,
) -> Page[RelationshipRead]:
    investigation = await resources.investigation(investigation_id)
    relationships, total = await uow.relationships.search(
        investigation_id,
        types=set(type) if type else None,
        min_confidence=min_confidence,
        limit=page.limit,
        offset=page.offset,
    )
    return Page(
        items=[
            RelationshipRead.from_domain(r, is_synthetic=investigation.is_synthetic)
            for r in relationships
        ],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/{relationship_id}", response_model=RelationshipRead)
async def get_relationship(
    relationship_id: UUID, resources: ResourcesDep, uow: UowDep
) -> RelationshipRead:
    relationship = await uow.relationships.get(relationship_id)
    if relationship is None:
        raise ResourceNotFoundError("relationship", relationship_id)
    investigation = await resources.investigation(relationship.investigation_id)
    return RelationshipRead.from_domain(relationship, is_synthetic=investigation.is_synthetic)
