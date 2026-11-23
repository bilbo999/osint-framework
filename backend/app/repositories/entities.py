"""Entity persistence."""

from __future__ import annotations

from collections.abc import Collection
from uuid import UUID

import sqlalchemy as sa

from app.domain.enums import EntityType
from app.domain.records import Entity
from app.models import EntityRow
from app.repositories.base import BaseRepository
from app.repositories.mappers import entity_to_domain, entity_to_row


class EntityRepository(BaseRepository):
    async def add(self, entity: Entity) -> None:
        self._session.add(entity_to_row(entity))
        await self._session.flush()

    async def update(self, entity: Entity) -> None:
        """Replace the stored row with the same id (`created_at` comes from `entity`)."""
        await self._session.merge(entity_to_row(entity))
        await self._session.flush()

    async def delete(self, entity_id: UUID) -> None:
        """Remove an entity; the database cascades to its relationships and conflicts."""
        await self._session.execute(sa.delete(EntityRow).where(EntityRow.id == entity_id))

    async def list_all(self, investigation_id: UUID) -> list[Entity]:
        """Every entity of the investigation (no paging: the correlation needs all of them)."""
        result = await self._session.scalars(
            sa.select(EntityRow)
            .where(EntityRow.investigation_id == investigation_id)
            .order_by(EntityRow.created_at, EntityRow.id)
        )
        return [entity_to_domain(r) for r in result]

    async def get(self, entity_id: UUID) -> Entity | None:
        row = await self._session.get(EntityRow, entity_id)
        return entity_to_domain(row) if row else None

    async def get_many(self, entity_ids: Collection[UUID]) -> list[Entity]:
        if not entity_ids:
            return []
        result = await self._session.scalars(
            sa.select(EntityRow).where(EntityRow.id.in_(list(entity_ids))).order_by(EntityRow.id)
        )
        return [entity_to_domain(r) for r in result]

    async def search(
        self,
        investigation_id: UUID,
        *,
        types: set[EntityType] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[Entity], int]:
        where = [EntityRow.investigation_id == investigation_id]
        if types:
            where.append(EntityRow.type.in_(sorted(types)))
        total = await self._session.scalar(
            sa.select(sa.func.count()).select_from(EntityRow).where(*where)
        )
        result = await self._session.scalars(
            sa.select(EntityRow)
            .where(*where)
            .order_by(EntityRow.created_at, EntityRow.id)
            .limit(limit)
            .offset(offset)
        )
        return [entity_to_domain(r) for r in result], int(total or 0)

    async def list_by_investigation(
        self,
        investigation_id: UUID,
        *,
        types: set[EntityType] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Entity]:
        stmt = sa.select(EntityRow).where(EntityRow.investigation_id == investigation_id)
        if types:
            stmt = stmt.where(EntityRow.type.in_(sorted(types)))
        stmt = stmt.order_by(EntityRow.created_at, EntityRow.id).limit(limit).offset(offset)
        return [entity_to_domain(r) for r in await self._session.scalars(stmt)]
