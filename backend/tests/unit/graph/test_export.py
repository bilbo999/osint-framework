"""Cytoscape and GraphML exports."""

from __future__ import annotations

from typing import Any, cast
from uuid import uuid4
from xml.etree import ElementTree as ET

from app.graph.export import GRAPHML_NS, CytoscapeGraph, to_cytoscape, to_graphml
from app.graph.store import InMemoryGraphStore, Subgraph
from tests.unit.graph.builders import make_sample


async def sample_subgraph() -> Subgraph:
    inv = uuid4()
    data = make_sample(inv)
    store = InMemoryGraphStore()
    await store.upsert_entities(data.entities)
    await store.upsert_relationships(data.relationships)
    return await store.subgraph(inv, None, 0.0, 100)


def split(graph: CytoscapeGraph) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(node data, edge data) in the order they appear in `elements`."""
    data = [cast("dict[str, Any]", e["data"]) for e in graph.elements]
    return [d for d in data if "source" not in d], [d for d in data if "source" in d]


async def test_cytoscape_elements_have_the_expected_shape() -> None:
    nodes, edges = split(to_cytoscape(await sample_subgraph()))
    assert len(nodes) == 8
    assert len(edges) == 6
    node = next(n for n in nodes if n["label"] == "example.com")
    assert node["type"] == "domain"
    assert {"id", "label", "type", "sources", "is_synthetic"} <= set(node)
    assert {"id", "source", "target", "label", "confidence", "provenance_kind"} <= set(edges[0])


async def test_cytoscape_is_stable_and_sorted_whatever_the_input_order() -> None:
    sub = await sample_subgraph()
    shuffled = Subgraph(nodes=list(reversed(sub.nodes)), edges=list(reversed(sub.edges)))
    first, second = to_cytoscape(sub), to_cytoscape(shuffled)
    assert first.model_dump_json() == second.model_dump_json()
    nodes, edges = split(first)
    assert [n["id"] for n in nodes] == sorted(n["id"] for n in nodes)
    assert [e["id"] for e in edges] == sorted(e["id"] for e in edges)
    # nodes come before edges
    kinds = [("source" in cast("dict[str, Any]", e["data"])) for e in first.elements]
    assert kinds == sorted(kinds)


async def test_every_edge_carries_provenance_and_inferences_are_flagged() -> None:
    _, edges = split(to_cytoscape(await sample_subgraph()))
    assert {e["provenance_kind"] for e in edges} == {"DERIVED", "CORRELATED"}
    for edge in edges:
        assert edge["is_inference"] is (edge["provenance_kind"] == "CORRELATED")


async def test_truncated_flag_is_carried() -> None:
    assert to_cytoscape(Subgraph(truncated=True)).truncated is True
    assert to_cytoscape(Subgraph()).elements == []


async def test_graphml_is_valid_xml_with_every_node_and_edge() -> None:
    sub = await sample_subgraph()
    root = ET.fromstring(to_graphml(sub))  # noqa: S314 - our own output
    ns = {"g": GRAPHML_NS}
    assert root.tag == f"{{{GRAPHML_NS}}}graphml"
    graph = root.find("g:graph", ns)
    assert graph is not None
    assert graph.get("edgedefault") == "directed"
    nodes = graph.findall("g:node", ns)
    edges = graph.findall("g:edge", ns)
    assert len(nodes) == 8
    assert len(edges) == 6
    node_ids = {n.get("id") for n in nodes}
    assert all(e.get("source") in node_ids and e.get("target") in node_ids for e in edges)
    declared = {k.get("id") for k in root.findall("g:key", ns)}
    used = {d.get("key") for d in graph.iter(f"{{{GRAPHML_NS}}}data")}
    assert used <= declared


async def test_graphml_escapes_special_characters() -> None:
    sub = await sample_subgraph()
    sub.nodes[0].value = 'A & B <"x">'
    root = ET.fromstring(to_graphml(sub))  # noqa: S314
    values = [d.text for d in root.iter(f"{{{GRAPHML_NS}}}data") if d.get("key") == "value"]
    assert 'A & B <"x">' in values


async def test_graphml_is_deterministic() -> None:
    sub = await sample_subgraph()
    assert to_graphml(sub) == to_graphml(Subgraph(nodes=sub.nodes[::-1], edges=sub.edges[::-1]))
