"""Graph query semantics. `graph_store` is parametrized: in-memory and (when configured) Neo4j."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest

from app.core.config import AppConfig, GraphSection
from app.domain import EntityType, ProvenanceKind
from app.graph.queries import GraphQueryError, GraphQueryService
from app.graph.store import GraphStore, InMemoryGraphStore, Subgraph
from tests.unit.graph.builders import Sample, make_sample

BIG = 1000


@pytest.fixture
def graph_config(app_config: AppConfig) -> GraphSection:
    return app_config.settings.graph


@pytest.fixture
async def sample(graph_store: GraphStore, investigation_id: UUID) -> Sample:
    data = make_sample(investigation_id)
    await graph_store.upsert_entities(data.entities)
    await graph_store.upsert_relationships(data.relationships)
    return data


@pytest.fixture
def service(graph_store: GraphStore, graph_config: GraphSection) -> GraphQueryService:
    return GraphQueryService(graph_store, graph_config)


def ids(sub: Subgraph) -> set[UUID]:
    return {n.id for n in sub.nodes}


# --------------------------------------------------------------------------- neighbours
async def test_neighbors_depth_one(graph_store: GraphStore, sample: Sample) -> None:
    sub = await graph_store.neighbors(sample.investigation_id, sample.domain.id, 1, None, 0.0, BIG)
    assert ids(sub) == {sample.domain.id, sample.person.id, sample.ip1.id, sample.sub.id}
    assert len(sub.edges) == 3
    assert sub.truncated is False
    assert sub.nodes[0].id == sample.domain.id  # the start node comes first


async def test_neighbors_grow_with_depth(graph_store: GraphStore, sample: Sample) -> None:
    two = await graph_store.neighbors(sample.investigation_id, sample.domain.id, 2, None, 0.0, BIG)
    three = await graph_store.neighbors(
        sample.investigation_id, sample.domain.id, 3, None, 0.0, BIG
    )
    assert sample.ip2.id in ids(two)
    assert sample.asn.id not in ids(two)
    assert sample.asn.id in ids(three)
    # org hangs off the person through a 0.6 edge: reachable at depth 2 without a floor
    assert sample.org.id in ids(two)


async def test_min_confidence_excludes_weak_edges_and_what_only_they_reach(
    graph_store: GraphStore, sample: Sample
) -> None:
    sub = await graph_store.neighbors(sample.investigation_id, sample.domain.id, 3, None, 0.7, BIG)
    assert ids(sub) == {sample.domain.id, sample.person.id, sample.ip1.id, sample.sub.id}
    assert all(edge.confidence >= 0.7 for edge in sub.edges)


async def test_neighbors_type_filter_applies_along_the_path(
    graph_store: GraphStore, sample: Sample
) -> None:
    sub = await graph_store.neighbors(
        sample.investigation_id, sample.domain.id, 3, {EntityType.IP_ADDRESS}, 0.0, BIG
    )
    # the subdomain (the only way to ip2) is filtered out, so ip2 is unreachable
    assert ids(sub) == {sample.domain.id, sample.ip1.id}


async def test_limit_reached_sets_truncated(graph_store: GraphStore, sample: Sample) -> None:
    capped = await graph_store.neighbors(sample.investigation_id, sample.domain.id, 3, None, 0.0, 3)
    assert len(capped.nodes) == 3
    assert capped.truncated is True
    assert capped.nodes[0].id == sample.domain.id
    exact = await graph_store.neighbors(sample.investigation_id, sample.domain.id, 1, None, 0.0, 4)
    assert len(exact.nodes) == 4
    assert exact.truncated is False  # everything fits exactly


async def test_unknown_start_node_gives_an_empty_subgraph(
    graph_store: GraphStore, sample: Sample
) -> None:
    sub = await graph_store.neighbors(sample.investigation_id, uuid4(), 2, None, 0.0, BIG)
    assert sub.nodes == []
    assert sub.edges == []


async def test_investigations_are_isolated(
    graph_store: GraphStore, sample: Sample, investigation_id: UUID
) -> None:
    other = make_sample(uuid4())
    try:
        await graph_store.upsert_entities(other.entities)
        await graph_store.upsert_relationships(other.relationships)
        # asking investigation A about a node of B finds nothing
        assert (
            await graph_store.neighbors(investigation_id, other.domain.id, 2, None, 0.0, BIG)
        ).nodes == []
        assert ids(await graph_store.subgraph(investigation_id, None, 0.0, BIG)) == {
            e.id for e in sample.entities
        }
        assert (
            await graph_store.shortest_path(investigation_id, sample.domain.id, other.asn.id, 5)
            is None
        )
    finally:
        await graph_store.delete_investigation(other.investigation_id)


# --------------------------------------------------------------------------- shortest path
async def test_shortest_path(graph_store: GraphStore, sample: Sample) -> None:
    path = await graph_store.shortest_path(
        sample.investigation_id, sample.domain.id, sample.asn.id, 5
    )
    assert path is not None
    assert [n.id for n in path.nodes] == [
        sample.domain.id,
        sample.sub.id,
        sample.ip2.id,
        sample.asn.id,
    ]
    assert len(path.edges) == 3


async def test_shortest_path_respects_max_depth_and_connectivity(
    graph_store: GraphStore, sample: Sample
) -> None:
    inv = sample.investigation_id
    assert await graph_store.shortest_path(inv, sample.domain.id, sample.asn.id, 2) is None
    assert await graph_store.shortest_path(inv, sample.domain.id, sample.lonely.id, 5) is None
    assert await graph_store.shortest_path(inv, sample.domain.id, uuid4(), 5) is None
    same = await graph_store.shortest_path(inv, sample.domain.id, sample.domain.id, 3)
    assert same is not None
    assert ids(same) == {sample.domain.id}
    assert same.edges == []


# --------------------------------------------------------------------------- subgraph
async def test_subgraph_returns_everything_without_filters(
    graph_store: GraphStore, sample: Sample
) -> None:
    sub = await graph_store.subgraph(sample.investigation_id, None, 0.0, BIG)
    assert ids(sub) == {e.id for e in sample.entities}
    assert len(sub.edges) == len(sample.relationships)
    assert sub.truncated is False


async def test_subgraph_min_confidence_drops_weak_edges_and_nodes_left_isolated(
    graph_store: GraphStore, sample: Sample
) -> None:
    sub = await graph_store.subgraph(sample.investigation_id, None, 0.7, BIG)
    assert sample.org.id not in ids(sub)  # its only edge is 0.6
    assert sample.lonely.id in ids(sub)  # never had an edge: not "left" isolated
    assert sample.ip2.id in ids(sub)  # lost the 0.6 edge but keeps ip2 -> asn (0.9)
    assert len(sub.edges) == 4
    assert all(e.confidence >= 0.7 for e in sub.edges)


async def test_subgraph_type_filter(graph_store: GraphStore, sample: Sample) -> None:
    sub = await graph_store.subgraph(
        sample.investigation_id, {EntityType.IP_ADDRESS, EntityType.DOMAIN}, 0.0, BIG
    )
    assert ids(sub) == {sample.ip1.id, sample.ip2.id, sample.domain.id}
    assert {(e.source, e.target) for e in sub.edges} == {(sample.domain.id, sample.ip1.id)}


async def test_subgraph_limit_sets_truncated(graph_store: GraphStore, sample: Sample) -> None:
    sub = await graph_store.subgraph(sample.investigation_id, None, 0.0, 3)
    assert len(sub.nodes) == 3
    assert sub.truncated is True
    assert all(e.source in ids(sub) and e.target in ids(sub) for e in sub.edges)


async def test_edges_keep_their_provenance(graph_store: GraphStore, sample: Sample) -> None:
    sub = await graph_store.subgraph(sample.investigation_id, None, 0.0, BIG)
    by_target = {e.target: e for e in sub.edges}
    assert by_target[sample.org.id].provenance_kind is ProvenanceKind.CORRELATED
    assert by_target[sample.ip1.id].provenance_kind is ProvenanceKind.DERIVED


# --------------------------------------------------------------------------- writes
async def test_upserts_are_idempotent_and_updates_replace(
    graph_store: GraphStore, sample: Sample
) -> None:
    await graph_store.upsert_entities(sample.entities)
    await graph_store.upsert_relationships(sample.relationships)
    sub = await graph_store.subgraph(sample.investigation_id, None, 0.0, BIG)
    assert len(sub.nodes) == len(sample.entities)
    assert len(sub.edges) == len(sample.relationships)

    weaker = sample.relationships[0].model_copy(update={"confidence": 0.1})
    await graph_store.upsert_relationships([weaker])
    after = await graph_store.subgraph(sample.investigation_id, None, 0.0, BIG)
    assert len(after.edges) == len(sample.relationships)
    assert next(e for e in after.edges if e.id == weaker.id).confidence == 0.1


async def test_relationship_without_both_endpoints_is_not_written(
    graph_store: GraphStore, investigation_id: UUID
) -> None:
    data = make_sample(investigation_id)
    await graph_store.upsert_entities([data.domain])
    await graph_store.upsert_relationships(data.relationships)  # only domain exists
    sub = await graph_store.subgraph(investigation_id, None, 0.0, BIG)
    assert ids(sub) == {data.domain.id}
    assert sub.edges == []


async def test_delete_relationships_and_investigation(
    graph_store: GraphStore, sample: Sample
) -> None:
    inv = sample.investigation_id
    await graph_store.delete_relationships(inv, [sample.relationships[0].id])
    assert len((await graph_store.subgraph(inv, None, 0.0, BIG)).edges) == 5
    await graph_store.delete_investigation(inv)
    empty = await graph_store.subgraph(inv, None, 0.0, BIG)
    assert empty.nodes == []
    assert empty.edges == []


async def test_delete_entities_removes_the_nodes_and_their_edges_only(
    graph_store: GraphStore, sample: Sample
) -> None:
    """M4: an entity nothing produces any more leaves the graph with every edge attached to it."""
    inv = sample.investigation_id
    before = await graph_store.subgraph(inv, None, 0.0, BIG)
    touching = [e for e in before.edges if sample.domain.id in (e.source, e.target)]
    assert touching  # the domain has edges, otherwise the test proves nothing

    await graph_store.delete_entities(inv, [sample.domain.id])
    await graph_store.delete_entities(inv, [])  # no-op
    await graph_store.delete_entities(inv, [uuid4()])  # unknown id: no-op

    after = await graph_store.subgraph(inv, None, 0.0, BIG)
    assert ids(after) == ids(before) - {sample.domain.id}
    assert len(after.edges) == len(before.edges) - len(touching)
    assert all(sample.domain.id not in (e.source, e.target) for e in after.edges)


async def test_delete_entities_never_touches_another_investigation(
    graph_store: GraphStore, sample: Sample
) -> None:
    other = uuid4()
    await graph_store.delete_entities(other, [sample.domain.id])  # right id, wrong investigation
    assert sample.domain.id in ids(
        await graph_store.subgraph(sample.investigation_id, None, 0.0, BIG)
    )


async def test_node_properties_are_projected(graph_store: GraphStore, sample: Sample) -> None:
    sub = await graph_store.subgraph(sample.investigation_id, {EntityType.DOMAIN}, 0.0, BIG)
    (node,) = sub.nodes
    assert node.value == "example.com"
    assert node.properties == {"is_synthetic": False, "sources": ["dns"]}


# --------------------------------------------------------------------------- query service
async def test_service_rejects_depth_above_the_configured_maximum(
    service: GraphQueryService, sample: Sample, graph_config: GraphSection
) -> None:
    inv = sample.investigation_id
    with pytest.raises(GraphQueryError):
        await service.expand(inv, sample.domain.id, depth=graph_config.max_expand_depth + 1)
    with pytest.raises(GraphQueryError):
        await service.expand(inv, sample.domain.id, depth=0)
    with pytest.raises(GraphQueryError):
        await service.shortest_path(
            inv, sample.domain.id, sample.asn.id, graph_config.max_expand_depth + 1
        )


async def test_service_rejects_limit_and_confidence_out_of_range(
    service: GraphQueryService, sample: Sample, graph_config: GraphSection
) -> None:
    inv = sample.investigation_id
    with pytest.raises(GraphQueryError):
        await service.subgraph(inv, limit=graph_config.max_nodes_returned + 1)
    with pytest.raises(GraphQueryError):
        await service.subgraph(inv, limit=0)
    with pytest.raises(GraphQueryError):
        await service.subgraph(inv, min_confidence=1.5)


async def test_service_applies_defaults_from_config(
    service: GraphQueryService, sample: Sample
) -> None:
    inv = sample.investigation_id
    expanded = await service.expand(inv, sample.domain.id)  # depth 1
    assert len(expanded.nodes) == 4
    assert len((await service.neighbors(inv, sample.domain.id)).nodes) == 4
    path = await service.shortest_path(inv, sample.domain.id, sample.asn.id)
    assert path is not None
    assert len(path.edges) == 3
    assert len((await service.subgraph(inv)).nodes) == len(sample.entities)


async def test_in_memory_store_counts_schema_calls() -> None:
    store = InMemoryGraphStore()
    await store.ensure_schema()
    assert store.schema_ensured == 1
