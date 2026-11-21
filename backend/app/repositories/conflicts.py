"""Conflict persistence: one row per (investigation, entity, attribute)."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

import sqlalchemy as sa

from app.domain.entity import Conflict
from app.models import ConflictRow
from app.repositories.base import BaseRepository
from app.repositories.mappers import conflict_to_domain, conflict_to_row


class ConflictRepository(BaseRepository):
    async def add(self, conflict: Conflict, *, now: datetime) -> None:
        self._session.add(conflict_to_row(conflict, now=now))
        await self._session.flush()

    async def update_values(self, conflict: Conflict, *, now: datetime) -> None:
        await self._session.execute(
            sa.update(ConflictRow)
            .where(ConflictRow.id == conflict.id)
            .values(
                values={v: [str(u) for u in ids] for v, ids in conflict.values.items()},
                updated_at=now,
            )
        )

    async def delete(self, conflict_id: UUID) -> None:
        await self._session.execute(sa.delete(ConflictRow).where(ConflictRow.id == conflict_id))

    async def list_by_investigation(self, investigation_id: UUID) -> list[Conflict]:
        result = await self._session.scalars(
            sa.select(ConflictRow)
            .where(ConflictRow.investigation_id == investigation_id)
            .order_by(ConflictRow.attribute, ConflictRow.id)
        )
        return [conflict_to_domain(r) for r in result]
