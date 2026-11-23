"""Graph stores: `Neo4jGraphStore` (production) and `InMemoryGraphStore` (tests).

Both implement the same semantics (the query tests run against both):

* Every read is scoped to one `investigation_id`.
* `neighbors`: nodes within `depth` hops (undirected) through edges with
  `confidence >= min_confidence`, and through nodes of the requested `types` (the start node is
  always kept). Ordered by (distance, id); the start node counts toward `limit`. The returned
  edges are every qualifying edge between the returned nodes.
* `subgraph`: nodes filtered by type, ordered by id. With a confidence floor, a node whose
  edges were all filtered out is dropped; a node that never had an edge stays.
* `shortest_path`: undirected, at most `max_depth` hops, `None` when there is no path.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Protocol
from uuid import UUID

from neo4j import AsyncDriver, AsyncManagedTransaction
from neo4j.exceptions import AuthError, ServiceUnavailable, SessionExpired
from pydantic import BaseModel, Field, JsonValue

from app.domain.enums import EntityType, ProvenanceKind, RelationType
from app.domain.records import Entity, Relationship
from app.graph import cypher
from app.graph.schema import ensure_schema as ensure_neo4j_schema

#: Nodes deleted per transaction when removing an investigation.
DELETE_CHUNK = 5000

_UNAVAILABLE = (ServiceUnavailable, SessionExpired, AuthError)


class GraphUnavailableError(Exception):
    """Neo4j cannot be reached (down, unreachable or rejecting credentials)."""


class GraphNode(BaseModel):
    id: UUID
    type: EntityType
    value: str
    properties: dict[str, JsonValue] = Field(default_factory=dict)


class GraphEdge(BaseModel):
    id: UUID
    type: RelationType
    source: UUID
    target: UUID
    confidence: float
    provenance_kind: ProvenanceKind


class Subgraph(BaseModel):
    nodes: list[GraphNode] = Field(default_factory=list)
    edges: list[GraphEdge] = Field(default_factory=list)
    truncated: bool = False


class GraphStore(Protocol):
    async def ensure_schema(self) -> None: ...
    async def upsert_entities(self, entities: Sequence[Entity]) -> None: ...
    async def upsert_relationships(self, relationships: Sequence[Relationship]) -> None: ...
    async def delete_relationships(
        self, investigation_id: UUID, relationship_ids: Sequence[UUID]
    ) -> None: ...
    async def delete_entities(self, investigation_id: UUID, entity_ids: Sequence[UUID]) -> None: ...
    async def delete_investigation(self, investigation_id: UUID) -> None: ...
    async def clear(self) -> None: ...
    async def neighbors(
        self,
        investigation_id: UUID,
        entity_id: UUID,
        depth: int,
        types: set[EntityType] | None,
        min_confidence: float,
        limit: int,
    ) -> Subgraph: ...
    async def shortest_path(
        self, investigation_id: UUID, a: UUID, b: UUID, max_depth: int
    ) -> Subgraph | None: ...
    async def subgraph(
        self,
        investigation_id: UUID,
        types: set[EntityType] | None,
        min_confidence: float,
        limit: int,
    ) -> Subgraph: ...


# --------------------------------------------------------------------------- row mapping
def node_properties(entity: Entity) -> dict[str, Any]:
    return {
        "investigation_id": str(entity.investigation_id),
        "type": entity.type.value,
        "value": entity.display_name or entity.normalized_value,
        "is_synthetic": entity.is_synthetic,
        "sources": sorted(entity.sources),
    }


def relationship_properties(rel: Relationship) -> dict[str, Any]:
    evidence_ids = {str(e.finding_id) for e in rel.evidence} | {str(f) for f in rel.finding_ids}
    return {
        "confidence": rel.confidence,
        "provenance_kind": rel.provenance_kind.value,
        "evidence_finding_ids": sorted(evidence_ids),
        "investigation_id": str(rel.investigation_id),
    }


def _node_from_map(data: dict[str, Any]) -> GraphNode:
    return GraphNode(
        id=UUID(data["id"]),
        type=EntityType(data["type"]),
        value=data["value"],
        properties={
            "is_synthetic": bool(data.get("is_synthetic", False)),
            "sources": list(data.get("sources") or []),
        },
    )


def _edge_from_map(data: dict[str, Any]) -> GraphEdge:
    return GraphEdge(
        id=UUID(data["id"]),
        type=RelationType(data["type"]),
        source=UUID(data["source"]),
        target=UUID(data["target"]),
        confidence=float(data["confidence"]),
        provenance_kind=ProvenanceKind(data["provenance_kind"]),
    )


def _type_values(types: set[EntityType] | None) -> list[str] | None:
    return None if types is None else sorted(t.value for t in types)


# --------------------------------------------------------------------------- Neo4j
class Neo4jGraphStore:
    """One session per operation. Connectivity failures become `GraphUnavailableError`."""

    def __init__(self, driver: AsyncDriver) -> None:
        self._driver = driver

    async def _write(self, work: Callable[[AsyncManagedTransaction], Awaitable[Any]]) -> Any:
        try:
            async with self._driver.session() as session:
                return await session.execute_write(work)
        except _UNAVAILABLE as exc:
            raise GraphUnavailableError(type(exc).__name__) from exc

    async def _read(self, work: Callable[[AsyncManagedTransaction], Awaitable[Any]]) -> Any:
        try:
            async with self._driver.session() as session:
                return await session.execute_read(work)
        except _UNAVAILABLE as exc:
            raise GraphUnavailableError(type(exc).__name__) from exc

    async def ensure_schema(self) -> None:
        try:
            await ensure_neo4j_schema(self._driver)
        except _UNAVAILABLE as exc:
            raise GraphUnavailableError(type(exc).__name__) from exc

    async def upsert_entities(self, entities: Sequence[Entity]) -> None:
        by_type: dict[EntityType, list[dict[str, Any]]] = {}
        for entity in entities:
            by_type.setdefault(entity.type, []).append(
                {"id": str(entity.id), "props": node_properties(entity)}
            )
        if not by_type:
            return
        queries = [(cypher.upsert_entities_query(t), rows) for t, rows in by_type.items()]

        async def work(tx: AsyncManagedTransaction) -> None:
            for query, rows in queries:
                await tx.run(query, rows=rows)

        await self._write(work)

    async def upsert_relationships(self, relationships: Sequence[Relationship]) -> None:
        by_type: dict[RelationType, list[dict[str, Any]]] = {}
        for rel in relationships:
            by_type.setdefault(rel.type, []).append(
                {
                    "id": str(rel.id),
                    "source": str(rel.source_entity_id),
                    "target": str(rel.target_entity_id),
                    "investigation_id": str(rel.investigation_id),
                    "props": relationship_properties(rel),
                }
            )
        if not by_type:
            return
        queries = [(cypher.upsert_relationships_query(t), rows) for t, rows in by_type.items()]

        async def work(tx: AsyncManagedTransaction) -> None:
            for query, rows in queries:
                await tx.run(query, rows=rows)

        await self._write(work)

    async def delete_relationships(
        self, investigation_id: UUID, relationship_ids: Sequence[UUID]
    ) -> None:
        if not relationship_ids:
            return
        ids = [str(i) for i in relationship_ids]

        async def work(tx: AsyncManagedTransaction) -> None:
            await tx.run(
                cypher.delete_relationships_query(),
                ids=ids,
                investigation_id=str(investigation_id),
            )

        await self._write(work)

    async def delete_entities(self, investigation_id: UUID, entity_ids: Sequence[UUID]) -> None:
        if not entity_ids:
            return
        ids = [str(i) for i in entity_ids]

        async def work(tx: AsyncManagedTransaction) -> None:
            await tx.run(
                cypher.delete_entities_query(), ids=ids, investigation_id=str(investigation_id)
            )

        await self._write(work)

    async def _delete_chunked(self, query: str, **params: Any) -> None:
        async def work(tx: AsyncManagedTransaction) -> int:
            result = await tx.run(query, chunk=DELETE_CHUNK, **params)
            record = await result.single()
            return int(record["deleted"]) if record else 0

        while await self._write(work) > 0:
            pass

    async def delete_investigation(self, investigation_id: UUID) -> None:
        await self._delete_chunked(
            cypher.delete_investigation_chunk_query(), investigation_id=str(investigation_id)
        )

    async def clear(self) -> None:
        await self._delete_chunked(cypher.delete_all_chunk_query())

    @staticmethod
    async def _edges_among(
        tx: AsyncManagedTransaction, investigation_id: UUID, ids: list[str], min_conf: float
    ) -> list[GraphEdge]:
        if len(ids) < 2:
            return []
        result = await tx.run(
            cypher.edges_among_query(),
            ids=ids,
            investigation_id=str(investigation_id),
            min_confidence=min_conf,
        )
        return [_edge_from_map(rec.data()) async for rec in result]

    async def neighbors(
        self,
        investigation_id: UUID,
        entity_id: UUID,
        depth: int,
        types: set[EntityType] | None,
        min_confidence: float,
        limit: int,
    ) -> Subgraph:
        inv, eid = str(investigation_id), str(entity_id)
        query = cypher.neighbor_nodes_query(depth)
        type_values = _type_values(types)

        async def work(tx: AsyncManagedTransaction) -> Subgraph:
            start_result = await tx.run(
                cypher.node_query(),
                entity_id=eid,
                investigation_id=inv,
            )
            start = await start_result.single()
            if start is None:
                return Subgraph()
            result = await tx.run(
                query,
                entity_id=eid,
                investigation_id=inv,
                min_confidence=min_confidence,
                types=type_values,
                fetch=limit,  # others kept = limit - 1; reaching `limit` rows means truncated
            )
            rows = [rec["node"] async for rec in result]
            nodes = [_node_from_map(start["node"])]
            nodes += [_node_from_map(r) for r in rows[: limit - 1]]
            edges = await self._edges_among(
                tx, investigation_id, [str(n.id) for n in nodes], min_confidence
            )
            return Subgraph(nodes=nodes, edges=edges, truncated=len(rows) >= limit)

        return await self._read(work)  # type: ignore[no-any-return]

    async def subgraph(
        self,
        investigation_id: UUID,
        types: set[EntityType] | None,
        min_confidence: float,
        limit: int,
    ) -> Subgraph:
        inv = str(investigation_id)
        type_values = _type_values(types)

        async def work(tx: AsyncManagedTransaction) -> Subgraph:
            result = await tx.run(
                cypher.subgraph_nodes_query(),
                investigation_id=inv,
                types=type_values,
                min_confidence=min_confidence,
                fetch=limit + 1,
            )
            rows = [rec["node"] async for rec in result]
            nodes = [_node_from_map(r) for r in rows[:limit]]
            edges = await self._edges_among(
                tx, investigation_id, [str(n.id) for n in nodes], min_confidence
            )
            return Subgraph(nodes=nodes, edges=edges, truncated=len(rows) > limit)

        return await self._read(work)  # type: ignore[no-any-return]

    async def shortest_path(
        self, investigation_id: UUID, a: UUID, b: UUID, max_depth: int
    ) -> Subgraph | None:
        inv = str(investigation_id)
        query = cypher.shortest_path_query(max_depth)

        async def work(tx: AsyncManagedTransaction) -> Subgraph | None:
            if a == b:
                single = await tx.run(cypher.node_query(), entity_id=str(a), investigation_id=inv)
                record = await single.single()
                return None if record is None else Subgraph(nodes=[_node_from_map(record["node"])])
            result = await tx.run(query, a=str(a), b=str(b), investigation_id=inv)
            row = await result.single()
            if row is None:
                return None
            return Subgraph(
                nodes=[_node_from_map(n) for n in row["nodes"]],
                edges=[_edge_from_map(e) for e in row["edges"]],
            )

        return await self._read(work)  # type: ignore[no-any-return]


# --------------------------------------------------------------------------- in memory
class InMemoryGraphStore:
    """Reference implementation of the query semantics, used by unit tests."""

    def __init__(self) -> None:
        self._nodes: dict[UUID, tuple[UUID, GraphNode]] = {}  # id -> (investigation_id, node)
        self._edges: dict[UUID, tuple[UUID, GraphEdge]] = {}
        self.schema_ensured = 0

    async def ensure_schema(self) -> None:
        self.schema_ensured += 1

    async def upsert_entities(self, entities: Sequence[Entity]) -> None:
        for entity in entities:
            props = node_properties(entity)
            self._nodes[entity.id] = (
                entity.investigation_id,
                GraphNode(
                    id=entity.id,
                    type=entity.type,
                    value=props["value"],
                    properties={"is_synthetic": props["is_synthetic"], "sources": props["sources"]},
                ),
            )

    async def upsert_relationships(self, relationships: Sequence[Relationship]) -> None:
        for rel in relationships:
            source = self._nodes.get(rel.source_entity_id)
            target = self._nodes.get(rel.target_entity_id)
            # Same as Cypher's MATCH ... MATCH ... MERGE: a missing endpoint writes nothing.
            if (
                source is None
                or target is None
                or source[0] != rel.investigation_id
                or target[0] != rel.investigation_id
            ):
                continue
            self._edges[rel.id] = (
                rel.investigation_id,
                GraphEdge(
                    id=rel.id,
                    type=rel.type,
                    source=rel.source_entity_id,
                    target=rel.target_entity_id,
                    confidence=rel.confidence,
                    provenance_kind=rel.provenance_kind,
                ),
            )

    async def delete_relationships(
        self, investigation_id: UUID, relationship_ids: Sequence[UUID]
    ) -> None:
        for rid in relationship_ids:
            entry = self._edges.get(rid)
            if entry is not None and entry[0] == investigation_id:
                del self._edges[rid]

    async def delete_entities(self, investigation_id: UUID, entity_ids: Sequence[UUID]) -> None:
        gone = {i for i in entity_ids if i in self._nodes and self._nodes[i][0] == investigation_id}
        for entity_id in gone:
            del self._nodes[entity_id]
        self._edges = {
            k: v
            for k, v in self._edges.items()
            if v[1].source not in gone and v[1].target not in gone
        }

    async def delete_investigation(self, investigation_id: UUID) -> None:
        self._nodes = {k: v for k, v in self._nodes.items() if v[0] != investigation_id}
        self._edges = {k: v for k, v in self._edges.items() if v[0] != investigation_id}

    async def clear(self) -> None:
        self._nodes.clear()
        self._edges.clear()

    # -- helpers
    def _edges_of(self, investigation_id: UUID) -> list[GraphEdge]:
        return [e for inv, e in self._edges.values() if inv == investigation_id]

    def _edges_among(
        self, investigation_id: UUID, ids: set[UUID], min_conf: float
    ) -> list[GraphEdge]:
        found = [
            e
            for e in self._edges_of(investigation_id)
            if e.source in ids and e.target in ids and e.confidence >= min_conf
        ]
        return sorted(found, key=lambda e: str(e.id))

    def _node(self, investigation_id: UUID, node_id: UUID) -> GraphNode | None:
        entry = self._nodes.get(node_id)
        return entry[1] if entry is not None and entry[0] == investigation_id else None

    # -- queries
    async def neighbors(
        self,
        investigation_id: UUID,
        entity_id: UUID,
        depth: int,
        types: set[EntityType] | None,
        min_confidence: float,
        limit: int,
    ) -> Subgraph:
        start = self._node(investigation_id, entity_id)
        if start is None:
            return Subgraph()
        adjacency: dict[UUID, set[UUID]] = {}
        for edge in self._edges_of(investigation_id):
            if edge.confidence >= min_confidence:
                adjacency.setdefault(edge.source, set()).add(edge.target)
                adjacency.setdefault(edge.target, set()).add(edge.source)
        dist = {entity_id: 0}
        queue = deque([entity_id])
        while queue:
            current = queue.popleft()
            if dist[current] >= depth:
                continue
            for other in adjacency.get(current, ()):
                node = self._node(investigation_id, other)
                if other in dist or node is None or (types is not None and node.type not in types):
                    continue
                dist[other] = dist[current] + 1
                queue.append(other)
        others = sorted((d, str(i)) for i, d in dist.items() if i != entity_id)
        kept = [UUID(i) for _, i in others[: limit - 1]]
        nodes = [start] + [self._nodes[i][1] for i in kept]
        edges = self._edges_among(investigation_id, {n.id for n in nodes}, min_confidence)
        return Subgraph(nodes=nodes, edges=edges, truncated=len(others) >= limit)

    async def subgraph(
        self,
        investigation_id: UUID,
        types: set[EntityType] | None,
        min_confidence: float,
        limit: int,
    ) -> Subgraph:
        all_edges = self._edges_of(investigation_id)
        has_edge = {e.source for e in all_edges} | {e.target for e in all_edges}
        qualifying = {
            end for e in all_edges if e.confidence >= min_confidence for end in (e.source, e.target)
        }
        candidates = sorted(
            (
                node
                for inv, node in self._nodes.values()
                if inv == investigation_id
                and (types is None or node.type in types)
                and (node.id not in has_edge or node.id in qualifying)
            ),
            key=lambda n: str(n.id),
        )
        nodes = candidates[:limit]
        edges = self._edges_among(investigation_id, {n.id for n in nodes}, min_confidence)
        return Subgraph(nodes=nodes, edges=edges, truncated=len(candidates) > limit)

    async def shortest_path(
        self, investigation_id: UUID, a: UUID, b: UUID, max_depth: int
    ) -> Subgraph | None:
        start, goal = self._node(investigation_id, a), self._node(investigation_id, b)
        if start is None or goal is None:
            return None
        if a == b:
            return Subgraph(nodes=[start])
        adjacency: dict[UUID, list[tuple[UUID, GraphEdge]]] = {}
        for edge in sorted(self._edges_of(investigation_id), key=lambda e: str(e.id)):
            adjacency.setdefault(edge.source, []).append((edge.target, edge))
            adjacency.setdefault(edge.target, []).append((edge.source, edge))
        came: dict[UUID, tuple[UUID, GraphEdge] | None] = {a: None}
        queue = deque([(a, 0)])
        while queue:
            current, d = queue.popleft()
            if current == b:
                break
            if d >= max_depth:
                continue
            for other, edge in adjacency.get(current, ()):
                if other not in came:
                    came[other] = (current, edge)
                    queue.append((other, d + 1))
        if b not in came:
            return None
        path_nodes: list[UUID] = [b]
        path_edges: list[GraphEdge] = []
        cursor = b
        while (step := came[cursor]) is not None:
            cursor, edge = step
            path_nodes.append(cursor)
            path_edges.append(edge)
        path_nodes.reverse()
        path_edges.reverse()
        return Subgraph(nodes=[self._nodes[i][1] for i in path_nodes], edges=path_edges)
