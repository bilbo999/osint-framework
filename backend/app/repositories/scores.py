"""Score persistence (Phase 7): the Exposure Score with every contribution behind it."""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa

from app.domain.records import Score
from app.domain.score import ExposureScore
from app.models import ScoreContributionRow, ScoreRow
from app.repositories.base import BaseRepository
from app.repositories.mappers import (
    exposure_to_domain,
    exposure_to_rows,
    score_to_domain,
    score_to_row,
)


class ScoreRepository(BaseRepository):
    async def add(self, score: Score) -> None:
        self._session.add(score_to_row(score))
        await self._session.flush()

    async def latest(self, investigation_id: UUID) -> Score | None:
        row = await self._session.scalar(self._latest_stmt(investigation_id))
        return score_to_domain(row) if row else None

    async def list_by_investigation(self, investigation_id: UUID) -> list[Score]:
        result = await self._session.scalars(
            sa.select(ScoreRow)
            .where(ScoreRow.investigation_id == investigation_id)
            .order_by(ScoreRow.created_at, ScoreRow.id)
        )
        return [score_to_domain(r) for r in result]

    # ------------------------------------------------------------------ exposure score
    async def add_exposure(self, score: ExposureScore) -> None:
        """Store a new score and its contributions. Scores are never overwritten (history)."""
        row, contributions = exposure_to_rows(score)
        self._session.add(row)
        await self._session.flush()  # the score row must exist before its contributions
        self._session.add_all(contributions)
        await self._session.flush()

    async def get_exposure(self, score_id: UUID) -> ExposureScore | None:
        row = await self._session.get(ScoreRow, score_id)
        return await self._load_exposure(row) if row else None

    async def latest_exposure(self, investigation_id: UUID) -> ExposureScore | None:
        row = await self._session.scalar(self._latest_stmt(investigation_id))
        return await self._load_exposure(row) if row else None

    @staticmethod
    def _latest_stmt(investigation_id: UUID) -> sa.Select[ScoreRow]:
        return (
            sa.select(ScoreRow)
            .where(ScoreRow.investigation_id == investigation_id)
            .order_by(ScoreRow.created_at.desc(), ScoreRow.id)
            .limit(1)
        )

    async def _load_exposure(self, row: ScoreRow) -> ExposureScore | None:
        if "categories" not in row.breakdown:
            return None  # a plain Score (not produced by the exposure calculator)
        result = await self._session.scalars(
            sa.select(ScoreContributionRow)
            .where(ScoreContributionRow.score_id == row.id)
            .order_by(ScoreContributionRow.position)
        )
        return exposure_to_domain(row, list(result))
