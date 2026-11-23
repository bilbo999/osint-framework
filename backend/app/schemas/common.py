"""Shared API shapes: pagination envelope and RFC 9457 problem details."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

PROBLEM_MEDIA_TYPE = "application/problem+json"


class Page[T](BaseModel):
    """`{items, total, limit, offset}`: `total` counts every match, not only this page."""

    items: list[T]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class Problem(BaseModel):
    """RFC 9457 `application/problem+json`. `errors` lists the field problems of a 422."""

    model_config = ConfigDict(extra="allow")

    type: str = "about:blank"
    title: str
    status: int
    detail: str | None = None
    instance: str | None = None
    request_id: str | None = None
    errors: list[dict[str, object]] | None = None


#: Responses every authenticated endpoint can produce (documented in OpenAPI).
ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    401: {"model": Problem, "description": "Not authenticated."},
    403: {"model": Problem, "description": "The role does not allow this operation."},
    404: {"model": Problem, "description": "Resource not found."},
    422: {"model": Problem, "description": "Invalid input."},
    429: {"model": Problem, "description": "Rate limit exceeded (see Retry-After)."},
}
