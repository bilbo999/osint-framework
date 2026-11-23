"""Exposure Score: latest, history and per-category detail (every point traces to a finding)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path

from app.api.deps import PageDep, ResourcesDep, UowDep
from app.domain.score import ExposureScore
from app.schemas.common import ERROR_RESPONSES, Page
from app.schemas.score import CategoryScoreRead, ExposureScoreRead, ScoreHistoryItem
from app.services.errors import ResourceNotFoundError

router = APIRouter(prefix="/scores", tags=["scores"], responses=ERROR_RESPONSES)


async def _latest(uow: UowDep, investigation_id: UUID) -> ExposureScore:
    score = await uow.scores.latest_exposure(investigation_id)
    if score is None:
        raise ResourceNotFoundError("score", investigation_id)  # nothing was scored yet
    return score


@router.get("/{investigation_id}", response_model=ExposureScoreRead)
async def latest_score(
    investigation_id: UUID, resources: ResourcesDep, uow: UowDep
) -> ExposureScoreRead:
    """Latest Exposure Score with its categories and contributions (404 until one is computed)."""
    await resources.investigation(investigation_id)
    return ExposureScoreRead.from_domain(await _latest(uow, investigation_id))


@router.get("/{investigation_id}/history", response_model=Page[ScoreHistoryItem])
async def score_history(
    investigation_id: UUID, resources: ResourcesDep, uow: UowDep, page: PageDep
) -> Page[ScoreHistoryItem]:
    """Every calculation, newest first (scores are never overwritten)."""
    investigation = await resources.investigation(investigation_id)
    scores = sorted(
        await uow.scores.list_by_investigation(investigation_id),
        key=lambda s: (s.created_at, str(s.id)),
        reverse=True,
    )
    window = scores[page.offset : page.offset + page.limit]
    return Page(
        items=[
            ScoreHistoryItem.from_domain(s, is_synthetic=investigation.is_synthetic) for s in window
        ],
        total=len(scores),
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/{investigation_id}/categories/{name}", response_model=CategoryScoreRead)
async def score_category(
    investigation_id: UUID,
    name: Annotated[str, Path(pattern=r"^[a-z][a-z0-9_]{0,63}$")],
    resources: ResourcesDep,
    uow: UowDep,
) -> CategoryScoreRead:
    """One category of the latest score; `is_synthetic` and `is_inference` come with it."""
    await resources.investigation(investigation_id)
    score = await _latest(uow, investigation_id)
    for category in score.categories:
        if category.name == name:
            return CategoryScoreRead.from_domain(category)
    raise ResourceNotFoundError("category", name)
