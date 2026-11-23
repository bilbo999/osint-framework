"""Graph queries and export (the projection lives in Neo4j, scoped per investigation)."""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Response

from app.api.deps import GraphDep, ResourcesDep, UowDep
from app.domain.enums import EntityType
from app.graph.export import to_cytoscape, to_graphml
from app.schemas.common import ERROR_RESPONSES
from app.schemas.graph import GraphRead
from app.services.errors import ResourceNotFoundError

router = APIRouter(prefix="/graph", tags=["graph"], responses=ERROR_RESPONSES)

Types = Annotated[list[EntityType] | None, Query()]
MinConfidence = Annotated[float | None, Query(ge=0.0, le=1.0)]
Limit = Annotated[int | None, Query(ge=1)]


async def _require_entity(uow: UowDep, investigation_id: UUID, entity_id: UUID) -> None:
    """The entity must belong to the investigation (otherwise it is 'not found')."""
    entity = await uow.entities.get(entity_id)
    if entity is None or entity.investigation_id != investigation_id:
        raise ResourceNotFoundError("entity", entity_id)


@router.get("/{investigation_id}", response_model=GraphRead)
async def get_graph(
    investigation_id: UUID,
    resources: ResourcesDep,
    graph: GraphDep,
    types: Types = None,
    min_confidence: MinConfidence = None,
    limit: Limit = None,
) -> GraphRead:
    """Nodes and edges as Cytoscape elements; edges carry `provenance_kind` and `is_inference`."""
    investigation = await resources.investigation(investigation_id)
    subgraph = await graph.subgraph(
        investigation_id,
        types=set(types) if types else None,
        min_confidence=min_confidence,
        limit=limit,
    )
    return GraphRead.from_subgraph(subgraph, is_synthetic=investigation.is_synthetic)


@router.get("/{investigation_id}/neighbors/{entity_id}", response_model=GraphRead)
async def get_neighbors(
    investigation_id: UUID,
    entity_id: UUID,
    resources: ResourcesDep,
    uow: UowDep,
    graph: GraphDep,
    depth: Annotated[int, Query(ge=1)] = 1,
    types: Types = None,
    min_confidence: MinConfidence = None,
    limit: Limit = None,
) -> GraphRead:
    """Entities within `depth` hops (bounded by `graph.max_expand_depth`)."""
    investigation = await resources.investigation(investigation_id)
    await _require_entity(uow, investigation_id, entity_id)
    subgraph = await graph.expand(
        investigation_id,
        entity_id,
        depth,
        types=set(types) if types else None,
        min_confidence=min_confidence,
        limit=limit,
    )
    return GraphRead.from_subgraph(subgraph, is_synthetic=investigation.is_synthetic)


@router.get("/{investigation_id}/path", response_model=GraphRead)
async def get_path(
    investigation_id: UUID,
    resources: ResourcesDep,
    uow: UowDep,
    graph: GraphDep,
    from_: Annotated[UUID, Query(alias="from")],
    to: UUID,
) -> GraphRead:
    """Shortest path between two entities; `found: false` (200) when they are not connected."""
    investigation = await resources.investigation(investigation_id)
    await _require_entity(uow, investigation_id, from_)
    await _require_entity(uow, investigation_id, to)
    path = await graph.shortest_path(investigation_id, from_, to)
    return GraphRead.from_subgraph(path, is_synthetic=investigation.is_synthetic)


@router.get(
    "/{investigation_id}/export",
    responses={200: {"content": {"application/json": {}, "application/graphml+xml": {}}}},
)
async def export_graph(
    investigation_id: UUID,
    resources: ResourcesDep,
    graph: GraphDep,
    format: Literal["json", "graphml"] = "json",
    types: Types = None,
    min_confidence: MinConfidence = None,
    limit: Limit = None,
) -> Response:
    await resources.investigation(investigation_id)
    subgraph = await graph.subgraph(
        investigation_id,
        types=set(types) if types else None,
        min_confidence=min_confidence,
        limit=limit,
    )
    if format == "graphml":
        return Response(
            to_graphml(subgraph),
            media_type="application/graphml+xml",
            headers={
                "Content-Disposition": f'attachment; filename="graph-{investigation_id}.graphml"'
            },
        )
    return Response(to_cytoscape(subgraph).model_dump_json(), media_type="application/json")
