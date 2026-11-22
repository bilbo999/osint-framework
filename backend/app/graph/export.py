"""Subgraph exports: Cytoscape elements JSON and GraphML.

Output is sorted (nodes by id, then edges by id) so equal graphs serialise identically.
Inferences stay labelled: each edge carries `provenance_kind` and `is_inference` (CORRELATED and
INFERRED are never presented as observed facts).
"""

from __future__ import annotations

import json
from xml.etree import ElementTree as ET

from pydantic import BaseModel, Field, JsonValue

from app.domain.enums import ProvenanceKind
from app.graph.store import Subgraph

GRAPHML_NS = "http://graphml.graphdrawing.org/xmlns"
_INFERRED = {ProvenanceKind.CORRELATED, ProvenanceKind.INFERRED}


class CytoscapeGraph(BaseModel):
    """`elements` is the array Cytoscape.js takes as-is: [{"data": {...}}, ...]."""

    elements: list[dict[str, JsonValue]] = Field(default_factory=list)
    truncated: bool = False


def to_cytoscape(subgraph: Subgraph) -> CytoscapeGraph:
    elements: list[dict[str, JsonValue]] = []
    for node in sorted(subgraph.nodes, key=lambda n: str(n.id)):
        data: dict[str, JsonValue] = {
            "id": str(node.id),
            "label": node.value,
            "type": node.type.value,
            **node.properties,
        }
        elements.append({"data": data})
    for edge in sorted(subgraph.edges, key=lambda e: str(e.id)):
        elements.append(
            {
                "data": {
                    "id": str(edge.id),
                    "source": str(edge.source),
                    "target": str(edge.target),
                    "label": edge.type.value,
                    "type": edge.type.value,
                    "confidence": edge.confidence,
                    "provenance_kind": edge.provenance_kind.value,
                    "is_inference": edge.provenance_kind in _INFERRED,
                }
            }
        )
    return CytoscapeGraph(elements=elements, truncated=subgraph.truncated)


def to_graphml(subgraph: Subgraph) -> str:
    ET.register_namespace("", GRAPHML_NS)
    root = ET.Element(f"{{{GRAPHML_NS}}}graphml")

    def key(key_id: str, domain: str, attr_type: str) -> None:
        ET.SubElement(
            root,
            f"{{{GRAPHML_NS}}}key",
            {"id": key_id, "for": domain, "attr.name": key_id, "attr.type": attr_type},
        )

    for key_id, attr_type in (
        ("type", "string"),
        ("value", "string"),
        ("is_synthetic", "boolean"),
        ("sources", "string"),
    ):
        key(key_id, "node", attr_type)
    for key_id, attr_type in (
        ("type", "string"),
        ("confidence", "double"),
        ("provenance_kind", "string"),
        ("is_inference", "boolean"),
    ):
        # GraphML keys are unique per id: edge ids get their own prefix.
        ET.SubElement(
            root,
            f"{{{GRAPHML_NS}}}key",
            {"id": f"e_{key_id}", "for": "edge", "attr.name": key_id, "attr.type": attr_type},
        )
    graph = ET.SubElement(root, f"{{{GRAPHML_NS}}}graph", {"id": "G", "edgedefault": "directed"})

    def data(parent: ET.Element, key_id: str, value: object) -> None:
        element = ET.SubElement(parent, f"{{{GRAPHML_NS}}}data", {"key": key_id})
        element.text = str(value).lower() if isinstance(value, bool) else str(value)

    for node in sorted(subgraph.nodes, key=lambda n: str(n.id)):
        element = ET.SubElement(graph, f"{{{GRAPHML_NS}}}node", {"id": str(node.id)})
        data(element, "type", node.type.value)
        data(element, "value", node.value)
        data(element, "is_synthetic", bool(node.properties.get("is_synthetic", False)))
        data(element, "sources", json.dumps(node.properties.get("sources", []), sort_keys=True))
    for edge in sorted(subgraph.edges, key=lambda e: str(e.id)):
        element = ET.SubElement(
            graph,
            f"{{{GRAPHML_NS}}}edge",
            {"id": str(edge.id), "source": str(edge.source), "target": str(edge.target)},
        )
        data(element, "e_type", edge.type.value)
        data(element, "e_confidence", edge.confidence)
        data(element, "e_provenance_kind", edge.provenance_kind.value)
        data(element, "e_is_inference", edge.provenance_kind in _INFERRED)
    ET.indent(root)
    return ET.tostring(root, encoding="unicode", xml_declaration=True)
