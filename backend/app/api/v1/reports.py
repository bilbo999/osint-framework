"""Reports. Generation belongs to the report engine; without one these answer 501."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Request, Response, status

from app.api.deps import PageDep, ResourcesDep, UowDep, Writer, actor_of
from app.reports.base import ReportRenderer
from app.schemas.common import ERROR_RESPONSES, Page
from app.schemas.report import ReportCreate, ReportRead
from app.services.errors import FeatureUnavailableError, ResourceNotFoundError

router = APIRouter(prefix="/reports", tags=["reports"], responses=ERROR_RESPONSES)

NOT_AVAILABLE = "report generation is not available in this deployment yet"


def _renderer(request: Request) -> ReportRenderer:
    renderer: ReportRenderer | None = getattr(request.app.state, "report_renderer", None)
    if renderer is None:
        raise FeatureUnavailableError(NOT_AVAILABLE, not_implemented=True)
    return renderer


@router.get("", response_model=Page[ReportRead])
async def list_reports(
    investigation_id: UUID, resources: ResourcesDep, uow: UowDep, page: PageDep
) -> Page[ReportRead]:
    await resources.investigation(investigation_id)
    reports = await uow.reports.list_by_investigation(investigation_id)
    window = reports[page.offset : page.offset + page.limit]
    return Page(
        items=[ReportRead.from_domain(r) for r in window],
        total=len(reports),
        limit=page.limit,
        offset=page.offset,
    )


@router.post("", response_model=ReportRead, status_code=status.HTTP_201_CREATED)
async def create_report(
    body: ReportCreate, user: Writer, request: Request, resources: ResourcesDep
) -> ReportRead:
    renderer = _renderer(request)
    await resources.investigation(body.investigation_id, write=True)
    report = await renderer.generate(
        body.investigation_id, body.format, body.title, actor=actor_of(user)
    )
    return ReportRead.from_domain(report)


@router.get("/{report_id}/download", response_class=Response)
async def download_report(
    report_id: UUID, request: Request, resources: ResourcesDep, uow: UowDep
) -> Response:
    renderer = _renderer(request)
    report = await uow.reports.get(report_id)
    if report is None:
        raise ResourceNotFoundError("report", report_id)
    await resources.investigation(report.investigation_id)
    if report.file_path is None:
        raise ResourceNotFoundError("report file", report_id)
    stored = await renderer.read(report)
    return Response(
        stored.content,
        media_type=stored.media_type,
        headers={"Content-Disposition": f'attachment; filename="{stored.filename}"'},
    )
