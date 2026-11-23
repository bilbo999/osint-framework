"""Collector runtime overrides and encrypted API keys."""

from __future__ import annotations

from sqlalchemy import delete, select

from app.domain.auth import CollectorOverrideRecord, CollectorSecretRecord
from app.models import CollectorOverrideRow, CollectorSecretRow
from app.repositories.base import BaseRepository


def _override(row: CollectorOverrideRow) -> CollectorOverrideRecord:
    return CollectorOverrideRecord.model_validate(row, from_attributes=True)


class CollectorOverrideRepository(BaseRepository):
    async def get(self, collector: str) -> CollectorOverrideRecord | None:
        row = await self._session.get(CollectorOverrideRow, collector)
        return _override(row) if row else None

    async def list_all(self) -> list[CollectorOverrideRecord]:
        result = await self._session.scalars(
            select(CollectorOverrideRow).order_by(CollectorOverrideRow.collector)
        )
        return [_override(r) for r in result]

    async def upsert(self, record: CollectorOverrideRecord) -> None:
        await self._session.merge(
            CollectorOverrideRow(
                collector=record.collector,
                enabled=record.enabled,
                timeout_seconds=record.timeout_seconds,
                rate_limit=record.rate_limit.model_dump() if record.rate_limit else None,
                updated_at=record.updated_at,
            )
        )
        await self._session.flush()


class CollectorSecretRepository(BaseRepository):
    async def get(self, collector: str) -> CollectorSecretRecord | None:
        row = await self._session.get(CollectorSecretRow, collector)
        return CollectorSecretRecord.model_validate(row, from_attributes=True) if row else None

    async def list_all(self) -> list[CollectorSecretRecord]:
        result = await self._session.scalars(
            select(CollectorSecretRow).order_by(CollectorSecretRow.collector)
        )
        return [CollectorSecretRecord.model_validate(r, from_attributes=True) for r in result]

    async def upsert(self, record: CollectorSecretRecord) -> None:
        await self._session.merge(CollectorSecretRow(**record.model_dump()))
        await self._session.flush()

    async def delete(self, collector: str) -> bool:
        result = await self._session.execute(
            delete(CollectorSecretRow).where(CollectorSecretRow.collector == collector)
        )
        return bool(getattr(result, "rowcount", 0))
