"""Cypher construction: labels/types only from the enums, values only as parameters."""

from __future__ import annotations

import pytest

from app.domain import EntityType, RelationType
from app.graph import cypher


def test_node_label_is_pascal_case_for_every_entity_type() -> None:
    labels = {t: cypher.node_label(t) for t in EntityType}
    assert labels[EntityType.IP_ADDRESS] == "IpAddress"
    assert labels[EntityType.AUTONOMOUS_SYSTEM] == "AutonomousSystem"
    assert labels[EntityType.DOMAIN] == "Domain"
    assert all(label.isalnum() and label[0].isupper() for label in labels.values())


@pytest.mark.parametrize("bad", ["Domain; MATCH (n) DETACH DELETE n", "robot", "", "DOMAIN"])
def test_label_outside_the_enum_is_rejected(bad: str) -> None:
    with pytest.raises(ValueError, match="not a valid EntityType"):
        cypher.node_label(bad)
    with pytest.raises(ValueError, match="not a valid EntityType"):
        cypher.upsert_entities_query(bad)


@pytest.mark.parametrize("bad", ["KNOWS", "owns", "OWNS]->() DELETE r //", ""])
def test_relationship_type_outside_the_enum_is_rejected(bad: str) -> None:
    with pytest.raises(ValueError, match="not a valid RelationType"):
        cypher.relationship_type(bad)
    with pytest.raises(ValueError, match="not a valid RelationType"):
        cypher.upsert_relationships_query(bad)


def test_string_values_of_the_enums_are_accepted() -> None:
    assert ":IpAddress" in cypher.upsert_entities_query("ip_address")
    assert "[r:RESOLVES_TO" in cypher.upsert_relationships_query("RESOLVES_TO")


def test_write_queries_take_values_as_parameters() -> None:
    entities = cypher.upsert_entities_query(EntityType.DOMAIN)
    relationships = cypher.upsert_relationships_query(RelationType.OWNS)
    assert "UNWIND $rows AS row" in entities
    assert "UNWIND $rows AS row" in relationships
    assert "row.id" in entities
    assert "row.props" in entities
    assert "row.source" in relationships
    assert "row.target" in relationships
    assert "$ids" in cypher.delete_relationships_query()
    assert "$investigation_id" in cypher.delete_investigation_chunk_query()


def test_read_queries_scope_by_investigation_and_use_parameters() -> None:
    for query in (
        cypher.node_query(),
        cypher.neighbor_nodes_query(2),
        cypher.subgraph_nodes_query(),
        cypher.edges_among_query(),
        cypher.shortest_path_query(3),
    ):
        assert "$investigation_id" in query


def test_variable_length_bounds_are_validated_and_always_present() -> None:
    assert "*1..3]" in cypher.neighbor_nodes_query(3)
    assert "[*..4]" in cypher.shortest_path_query(4)
    for bad in (0, -1, cypher.MAX_PATH_BOUND + 1):
        with pytest.raises(ValueError, match="path bound"):
            cypher.neighbor_nodes_query(bad)
        with pytest.raises(ValueError, match="path bound"):
            cypher.shortest_path_query(bad)
    with pytest.raises(ValueError, match="path bound"):
        cypher.shortest_path_query("3; DROP")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="path bound"):
        cypher.shortest_path_query(True)


def test_schema_statements_are_idempotent_and_cover_every_relation_type() -> None:
    statements = cypher.schema_statements()
    assert all("IF NOT EXISTS" in s for s in statements)
    assert any("REQUIRE n.id IS UNIQUE" in s for s in statements)
    for relation in RelationType:
        assert any(f"[r:{relation.value}]" in s for s in statements)
