"""Domain exceptions -> `application/problem+json` (RFC 9457).

Responses never carry stack traces or internal messages: unexpected errors become a generic 500
(the details go to the log with the request id).
"""

from __future__ import annotations

import traceback
from collections.abc import Mapping
from typing import Any

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.security import EncryptionNotConfiguredError
from app.graph.queries import GraphQueryError
from app.graph.store import GraphUnavailableError
from app.schemas.common import PROBLEM_MEDIA_TYPE, Problem
from app.services.errors import (
    AuthenticationError,
    ConflictError,
    FeatureUnavailableError,
    InvestigationClosedError,
    InvestigationNotFoundError,
    PermissionDeniedError,
    PersistenceError,
    ResourceNotFoundError,
    ServiceError,
    ServiceValidationError,
    TargetNotFoundError,
    UnknownCollectorError,
)

log = structlog.get_logger(__name__)

PROBLEM_TYPE_PREFIX = "urn:osint:problem:"

_TITLES: Mapping[int, str] = {
    400: "Bad request",
    401: "Authentication required",
    403: "Forbidden",
    404: "Not found",
    405: "Method not allowed",
    409: "Conflict",
    422: "Unprocessable entity",
    429: "Too many requests",
    500: "Internal server error",
    501: "Not implemented",
    503: "Service unavailable",
}


def problem_response(
    request: Request,
    status: int,
    *,
    detail: str | None = None,
    slug: str | None = None,
    errors: list[dict[str, Any]] | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    title = _TITLES.get(status, "Error")
    request_id = getattr(request.state, "request_id", None)
    body = Problem(
        type=f"{PROBLEM_TYPE_PREFIX}{slug}" if slug else "about:blank",
        title=title,
        status=status,
        detail=detail,
        instance=request.url.path,
        request_id=request_id,
        errors=errors,
    )
    out = dict(headers or {})
    if request_id:  # also for errors raised outside the request-context middleware
        out["X-Request-ID"] = request_id
    return JSONResponse(
        body.model_dump(exclude_none=True),
        status_code=status,
        media_type=PROBLEM_MEDIA_TYPE,
        headers=out,
    )


def _status_for(exc: Exception) -> tuple[int, str]:
    """(HTTP status, problem slug) for a domain exception."""
    match exc:
        case InvestigationNotFoundError() | ResourceNotFoundError() | TargetNotFoundError():
            return 404, "not-found"
        case AuthenticationError():
            return 401, "unauthenticated"
        case PermissionDeniedError():
            return 403, "forbidden"
        case InvestigationClosedError():
            return 409, "investigation-closed"
        case ConflictError():
            return 409, "conflict"
        case UnknownCollectorError() | ServiceValidationError() | GraphQueryError():
            return 422, "validation"
        case FeatureUnavailableError(not_implemented=True):
            return 501, "not-implemented"
        case FeatureUnavailableError() | GraphUnavailableError() | EncryptionNotConfiguredError():
            return 503, "unavailable"
        case PersistenceError():
            return 422, "validation"
        case _:
            return 500, "internal"


def _safe_detail(exc: Exception, status: int) -> str | None:
    """Domain messages are written for the user; anything unexpected stays generic."""
    if status == 401:
        return "Invalid or missing credentials."
    if status == 500 or isinstance(exc, GraphUnavailableError | EncryptionNotConfiguredError):
        return None
    return str(exc)


def install_error_handlers(app: FastAPI) -> None:
    async def service_error(request: Request, exc: Exception) -> JSONResponse:
        status, slug = _status_for(exc)
        headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
        return problem_response(
            request, status, detail=_safe_detail(exc, status), slug=slug, headers=headers
        )

    async def validation_error(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, RequestValidationError | ValidationError)  # noqa: S101
        errors = [
            {"loc": [str(p) for p in e["loc"]], "msg": str(e["msg"]), "type": str(e["type"])}
            for e in exc.errors()
        ]
        return problem_response(
            request, 422, detail="The request is not valid.", slug="validation", errors=errors
        )

    async def http_error(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, StarletteHTTPException)  # noqa: S101
        detail = exc.detail if isinstance(exc.detail, str) else None
        return problem_response(request, exc.status_code, detail=detail, headers=exc.headers)

    async def unexpected(request: Request, exc: Exception) -> JSONResponse:
        log.error(
            "unhandled_exception",
            error=type(exc).__name__,
            request_id=getattr(request.state, "request_id", None),
            # A plain string (last frames, no locals): the structured renderers stay small.
            traceback="".join(traceback.format_exception(type(exc), exc, exc.__traceback__, -8)),
        )
        return problem_response(request, 500, slug="internal")

    app.add_exception_handler(ServiceError, service_error)
    app.add_exception_handler(GraphQueryError, service_error)
    app.add_exception_handler(GraphUnavailableError, service_error)
    app.add_exception_handler(EncryptionNotConfiguredError, service_error)
    app.add_exception_handler(RequestValidationError, validation_error)
    app.add_exception_handler(ValidationError, validation_error)
    app.add_exception_handler(StarletteHTTPException, http_error)
    app.add_exception_handler(Exception, unexpected)
