"""Audit log persistence (append-only)."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa

from app.domain.records import AuditEvent
from app.models import AuditRow
from app.repositories.base import BaseRepository
from app.repositories.mappers import audit_to_domain, audit_to_row


class AuditRepository(BaseRepository):
    async def add(self, event: AuditEvent) -> None:
        self._session.add(audit_to_row(event))
        await self._session.flush()

    async def list_by_investigation(
        self, investigation_id: UUID, *, limit: int = 100, offset: int = 0
    ) -> list[AuditEvent]:
        result = await self._session.scalars(
            sa.select(AuditRow)
            .where(AuditRow.investigation_id == investigation_id)
            .order_by(AuditRow.created_at, AuditRow.id)
            .limit(limit)
            .offset(offset)
        )
        return [audit_to_domain(r) for r in result]

    async def list_by_action(self, action: str, *, limit: int = 100) -> list[AuditEvent]:
        result = await self._session.scalars(
            sa.select(AuditRow)
            .where(AuditRow.action == action)
            .order_by(AuditRow.created_at, AuditRow.id)
            .limit(limit)
        )
        return [audit_to_domain(r) for r in result]

    async def latest_by_action(self, investigation_id: UUID, action: str) -> AuditEvent | None:
        row = await self._session.scalar(
            sa.select(AuditRow)
            .where(AuditRow.investigation_id == investigation_id, AuditRow.action == action)
            .order_by(AuditRow.created_at.desc(), AuditRow.id.desc())
            .limit(1)
        )
        return audit_to_domain(row) if row else None

    async def search(
        self,
        *,
        action: str | None = None,
        actor: str | None = None,
        investigation_id: UUID | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[AuditEvent], int]:
        """Newest first; every filter is optional."""
        where = []
        if action is not None:
            where.append(AuditRow.action == action)
        if actor is not None:
            where.append(AuditRow.actor == actor)
        if investigation_id is not None:
            where.append(AuditRow.investigation_id == investigation_id)
        total = await self._session.scalar(
            sa.select(sa.func.count()).select_from(AuditRow).where(*where)
        )
        result = await self._session.scalars(
            sa.select(AuditRow)
            .where(*where)
            .order_by(AuditRow.created_at.desc(), AuditRow.id)
            .limit(limit)
            .offset(offset)
        )
        return [audit_to_domain(r) for r in result], int(total or 0)
