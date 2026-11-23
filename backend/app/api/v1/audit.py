"""Audit log (admin only)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from app.api.deps import Admin, PageDep, UowDep
from app.schemas.audit import AuditRead
from app.schemas.common import ERROR_RESPONSES, Page

router = APIRouter(prefix="/audit", tags=["audit"], responses=ERROR_RESPONSES)


@router.get("", response_model=Page[AuditRead])
async def list_audit(
    _admin: Admin,
    uow: UowDep,
    page: PageDep,
    action: Annotated[str | None, Query(max_length=64)] = None,
    actor: Annotated[str | None, Query(max_length=128)] = None,
    investigation_id: UUID | None = None,
) -> Page[AuditRead]:
    """Newest first. Entries never contain passwords, tokens or API keys."""
    events, total = await uow.audit.search(
        action=action,
        actor=actor,
        investigation_id=investigation_id,
        limit=page.limit,
        offset=page.offset,
    )
    return Page(
        items=[AuditRead.from_domain(e) for e in events],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )
