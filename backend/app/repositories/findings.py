"""Finding persistence."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime
from uuid import UUID

import sqlalchemy as sa

from app.domain.enums import FindingType, ProvenanceKind
from app.domain.finding import Finding
from app.domain.score import ConfidenceBreakdown, FindingScoring
from app.models import FindingRow
from app.repositories.base import BaseRepository
from app.repositories.mappers import finding_to_domain, finding_to_row


class FindingRepository(BaseRepository):
    async def add_many(
        self, findings: Sequence[Finding], *, created_at: datetime | None = None
    ) -> None:
        self._session.add_all([finding_to_row(f, created_at=created_at) for f in findings])
        await self._session.flush()

    async def get(self, finding_id: UUID) -> Finding | None:
        row = await self._session.get(FindingRow, finding_id)
        return finding_to_domain(row) if row else None

    async def list_by_investigation(
        self,
        investigation_id: UUID,
        *,
        types: set[FindingType] | None = None,
        min_confidence: float = 0.0,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Finding]:
        stmt = sa.select(FindingRow).where(
            FindingRow.investigation_id == investigation_id,
            FindingRow.confidence >= min_confidence,
        )
        if types:
            stmt = stmt.where(FindingRow.type.in_(sorted(types)))
        stmt = stmt.order_by(FindingRow.timestamp, FindingRow.id).limit(limit).offset(offset)
        result = await self._session.scalars(stmt)
        return [finding_to_domain(r) for r in result]

    async def search(
        self,
        investigation_id: UUID,
        *,
        types: set[FindingType] | None = None,
        min_confidence: float = 0.0,
        provenance: ProvenanceKind | None = None,
        source: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[Finding], int]:
        """Filtered page of findings and the total number matching the filters."""
        where = [
            FindingRow.investigation_id == investigation_id,
            FindingRow.confidence >= min_confidence,
        ]
        if types:
            where.append(FindingRow.type.in_(sorted(types)))
        if provenance is not None:
            where.append(FindingRow.provenance_kind == provenance)
        if source is not None:
            where.append(FindingRow.source == source)
        total = await self._session.scalar(
            sa.select(sa.func.count()).select_from(FindingRow).where(*where)
        )
        result = await self._session.scalars(
            sa.select(FindingRow)
            .where(*where)
            .order_by(FindingRow.timestamp, FindingRow.id)
            .limit(limit)
            .offset(offset)
        )
        return [finding_to_domain(r) for r in result], int(total or 0)

    async def scoring_for(self, finding_ids: Sequence[UUID]) -> dict[UUID, FindingScoring]:
        """Confidence breakdown and severity of the given findings."""
        if not finding_ids:
            return {}
        result = await self._session.execute(
            sa.select(
                FindingRow.id,
                FindingRow.confidence,
                FindingRow.confidence_factors,
                FindingRow.severity,
            ).where(FindingRow.id.in_(list(finding_ids)))
        )
        return {
            row.id: FindingScoring(
                finding_id=row.id,
                confidence=row.confidence,
                breakdown=(
                    ConfidenceBreakdown.model_validate(row.confidence_factors)
                    if row.confidence_factors
                    else None
                ),
                severity=row.severity,
            )
            for row in result
        }

    async def list_all(self, investigation_id: UUID) -> list[Finding]:
        """Every finding of the investigation, oldest first (no paging)."""
        result = await self._session.scalars(
            sa.select(FindingRow)
            .where(FindingRow.investigation_id == investigation_id)
            .order_by(FindingRow.timestamp, FindingRow.id)
        )
        return [finding_to_domain(r) for r in result]

    async def existing_ids(
        self, investigation_id: UUID, finding_ids: Collection[UUID]
    ) -> set[UUID]:
        """Those of `finding_ids` that exist in THIS investigation."""
        if not finding_ids:
            return set()
        result = await self._session.scalars(
            sa.select(FindingRow.id).where(
                FindingRow.investigation_id == investigation_id,
                FindingRow.id.in_(list(finding_ids)),
            )
        )
        return set(result)

    async def delete_by_targets(self, target_ids: Collection[UUID]) -> tuple[int, set[UUID]]:
        """Delete every finding of the given targets. Returns how many, and the ids of the
        evidence they pointed at (to be purged when nothing else references it)."""
        if not target_ids:
            return 0, set()
        ids = list(target_ids)
        evidence_ids = {
            e
            for e in await self._session.scalars(
                sa.select(FindingRow.evidence_id).where(
                    FindingRow.target_id.in_(ids), FindingRow.evidence_id.is_not(None)
                )
            )
            if e is not None
        }
        result = await self._session.execute(
            sa.delete(FindingRow).where(FindingRow.target_id.in_(ids))
        )
        return int(getattr(result, "rowcount", 0) or 0), evidence_ids

    async def count_by_investigation(self, investigation_id: UUID) -> int:
        result = await self._session.scalar(
            sa.select(sa.func.count())
            .select_from(FindingRow)
            .where(FindingRow.investigation_id == investigation_id)
        )
        return int(result or 0)

    async def update_scoring(self, scorings: Sequence[FindingScoring]) -> None:
        """Store the Phase 7 results (confidence, its breakdown and severity) of many findings."""
        if not scorings:
            return
        await self._session.execute(
            sa.update(FindingRow),
            [
                {
                    "id": s.finding_id,
                    "confidence": s.confidence,
                    "confidence_factors": (
                        s.breakdown.model_dump(mode="json") if s.breakdown else None
                    ),
                    "severity": s.severity,
                }
                for s in scorings
            ],
        )

    async def list_scoring(self, investigation_id: UUID) -> dict[UUID, FindingScoring]:
        """Confidence, breakdown and severity per finding of the investigation."""
        result = await self._session.execute(
            sa.select(
                FindingRow.id,
                FindingRow.confidence,
                FindingRow.confidence_factors,
                FindingRow.severity,
            ).where(FindingRow.investigation_id == investigation_id)
        )
        return {
            row.id: FindingScoring(
                finding_id=row.id,
                confidence=row.confidence,
                breakdown=(
                    ConfidenceBreakdown.model_validate(row.confidence_factors)
                    if row.confidence_factors
                    else None
                ),
                severity=row.severity,
            )
            for row in result
        }
