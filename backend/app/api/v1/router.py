"""Aggregates every v1 router."""

from fastapi import APIRouter

from app.api.v1 import (
    audit,
    auth,
    collectors,
    entities,
    evidence,
    findings,
    graph,
    health,
    investigations,
    relationships,
    reports,
    scores,
    targets,
)

api_router = APIRouter()
for module in (
    health,
    auth,
    investigations,
    targets,
    findings,
    evidence,
    entities,
    relationships,
    graph,
    scores,
    reports,
    collectors,
    audit,
):
    api_router.include_router(module.router)
