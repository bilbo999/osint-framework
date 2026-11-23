"""Graph DTO: Cytoscape elements plus the flags every response about an investigation carries."""

from __future__ import annotations

from pydantic import BaseModel, Field, JsonValue

from app.graph.export import to_cytoscape
from app.graph.store import Subgraph


class GraphRead(BaseModel):
    elements: list[dict[str, JsonValue]] = Field(default_factory=list)
    truncated: bool = False
    found: bool = True
    is_synthetic: bool

    @classmethod
    def from_subgraph(cls, subgraph: Subgraph | None, *, is_synthetic: bool) -> GraphRead:
        """`found=False` (no path between two entities) is a valid, empty answer, not an error."""
        if subgraph is None:
            return cls(found=False, is_synthetic=is_synthetic)
        cytoscape = to_cytoscape(subgraph)
        return cls(
            elements=cytoscape.elements, truncated=cytoscape.truncated, is_synthetic=is_synthetic
        )
