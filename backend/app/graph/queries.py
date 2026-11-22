"""GraphQueryService: validated read access to the projection (used by the API in Phase 8)."""

from __future__ import annotations

from uuid import UUID

from app.core.config import GraphSection
from app.domain.enums import EntityType
from app.graph.store import GraphStore, Subgraph


class GraphQueryError(ValueError):
    """A query parameter is outside what the configuration allows."""


class GraphQueryService:
    def __init__(self, store: GraphStore, config: GraphSection) -> None:
        self._store = store
        self._config = config

    def _depth(self, depth: int, *, name: str = "depth") -> int:
        maximum = self._config.max_expand_depth
        if not 1 <= depth <= maximum:
            raise GraphQueryError(f"{name} must be between 1 and {maximum}")
        return depth

    def _limit(self, limit: int | None) -> int:
        maximum = self._config.max_nodes_returned
        value = maximum if limit is None else limit
        if not 1 <= value <= maximum:
            raise GraphQueryError(f"limit must be between 1 and {maximum}")
        return value

    def _confidence(self, min_confidence: float | None) -> float:
        value = self._config.default_min_confidence if min_confidence is None else min_confidence
        if not 0.0 <= value <= 1.0:
            raise GraphQueryError("min_confidence must be between 0 and 1")
        return value

    async def expand(
        self,
        investigation_id: UUID,
        entity_id: UUID,
        depth: int = 1,
        *,
        types: set[EntityType] | None = None,
        min_confidence: float | None = None,
        limit: int | None = None,
    ) -> Subgraph:
        return await self._store.neighbors(
            investigation_id,
            entity_id,
            self._depth(depth),
            types,
            self._confidence(min_confidence),
            self._limit(limit),
        )

    async def neighbors(
        self,
        investigation_id: UUID,
        entity_id: UUID,
        *,
        types: set[EntityType] | None = None,
        min_confidence: float | None = None,
        limit: int | None = None,
    ) -> Subgraph:
        """Direct neighbours (depth 1)."""
        return await self.expand(
            investigation_id,
            entity_id,
            1,
            types=types,
            min_confidence=min_confidence,
            limit=limit,
        )

    async def shortest_path(
        self, investigation_id: UUID, a: UUID, b: UUID, max_depth: int | None = None
    ) -> Subgraph | None:
        bound = self._config.max_expand_depth if max_depth is None else max_depth
        return await self._store.shortest_path(
            investigation_id, a, b, self._depth(bound, name="max_depth")
        )

    async def subgraph(
        self,
        investigation_id: UUID,
        *,
        types: set[EntityType] | None = None,
        min_confidence: float | None = None,
        limit: int | None = None,
    ) -> Subgraph:
        return await self._store.subgraph(
            investigation_id, types, self._confidence(min_confidence), self._limit(limit)
        )
