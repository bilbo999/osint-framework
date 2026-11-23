"""Safe construction of Cypher (ADR-004).

Labels and relationship types cannot be parameters in Cypher, so they are the only things ever
interpolated into a query string, and only after being validated against the enums
(`EntityType`, `RelationType`). Every *value* travels as a `$parameter`. The variable-length
upper bound cannot be a parameter either: it is validated as a bounded integer.
"""

from __future__ import annotations

from app.domain.enums import EntityType, RelationType

#: Label shared by every node; all queries anchor on it (and on its unique `id`).
ENTITY_LABEL = "Entity"

#: Hard ceiling for any variable-length bound, independent of config (defence in depth).
MAX_PATH_BOUND = 10

#: Projection of a node into the properties `GraphNode` needs.
NODE_PROJECTION = "n {.id, .type, .value, .is_synthetic, .sources}"


def node_label(entity_type: EntityType | str) -> str:
    """`ip_address` -> `IpAddress`. Anything outside the enum raises ValueError."""
    member = EntityType(entity_type)
    return "".join(part.capitalize() for part in member.value.split("_"))


def relationship_type(relation_type: RelationType | str) -> str:
    """The enum value (already upper-case snake). Anything outside the enum raises ValueError."""
    return RelationType(relation_type).value


def _bound(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("path bound must be an integer")
    if not 1 <= value <= MAX_PATH_BOUND:
        raise ValueError(f"path bound must be between 1 and {MAX_PATH_BOUND}")
    return value


# --------------------------------------------------------------------------- schema
def schema_statements() -> list[str]:
    """Idempotent constraints and indexes (`IF NOT EXISTS`)."""
    statements = [
        f"CREATE CONSTRAINT entity_id_unique IF NOT EXISTS "
        f"FOR (n:{ENTITY_LABEL}) REQUIRE n.id IS UNIQUE",
        f"CREATE INDEX entity_investigation IF NOT EXISTS "
        f"FOR (n:{ENTITY_LABEL}) ON (n.investigation_id)",
        f"CREATE INDEX entity_type IF NOT EXISTS FOR (n:{ENTITY_LABEL}) ON (n.type)",
    ]
    for relation in RelationType:
        rel = relationship_type(relation)
        statements.append(
            f"CREATE INDEX rel_{rel.lower()}_id IF NOT EXISTS FOR ()-[r:{rel}]-() ON (r.id)"
        )
    return statements


# --------------------------------------------------------------------------- writes
def upsert_entities_query(entity_type: EntityType | str) -> str:
    label = node_label(entity_type)
    return (
        "UNWIND $rows AS row "
        f"MERGE (n:{ENTITY_LABEL}:{label} {{id: row.id}}) "
        "SET n += row.props"
    )


def upsert_relationships_query(relation_type: RelationType | str) -> str:
    rel = relationship_type(relation_type)
    return (
        "UNWIND $rows AS row "
        f"MATCH (a:{ENTITY_LABEL} {{id: row.source, investigation_id: row.investigation_id}}) "
        f"MATCH (b:{ENTITY_LABEL} {{id: row.target, investigation_id: row.investigation_id}}) "
        f"MERGE (a)-[r:{rel} {{id: row.id}}]->(b) "
        "SET r += row.props"
    )


def delete_relationships_query() -> str:
    return (
        "UNWIND $ids AS rid "
        "MATCH ()-[r {id: rid, investigation_id: $investigation_id}]->() "
        "DELETE r"
    )


def delete_entities_query() -> str:
    """Removes the given entities of one investigation together with their relationships."""
    return (
        f"UNWIND $ids AS eid MATCH (n:{ENTITY_LABEL} {{id: eid, investigation_id: $investigation_id}}) "
        "DETACH DELETE n"
    )


def delete_investigation_chunk_query() -> str:
    """Deletes at most `$chunk` nodes (and their relationships); repeat until it returns 0."""
    return (
        f"MATCH (n:{ENTITY_LABEL} {{investigation_id: $investigation_id}}) "
        "WITH n LIMIT $chunk DETACH DELETE n RETURN count(*) AS deleted"
    )


def delete_all_chunk_query() -> str:
    return (
        f"MATCH (n:{ENTITY_LABEL}) WITH n LIMIT $chunk DETACH DELETE n RETURN count(*) AS deleted"
    )


# --------------------------------------------------------------------------- reads
def node_query() -> str:
    return (
        f"MATCH (n:{ENTITY_LABEL} {{id: $entity_id, investigation_id: $investigation_id}}) "
        f"RETURN {NODE_PROJECTION} AS node"
    )


def neighbor_nodes_query(depth: int) -> str:
    """Nodes reachable from `$entity_id` within `depth` hops through qualifying edges/nodes.

    Ordered by (distance, id) so the `limit` cut is deterministic. The start node is excluded
    (the caller adds it).
    """
    bound = _bound(depth)
    return (
        f"MATCH p = (c:{ENTITY_LABEL} {{id: $entity_id, investigation_id: $investigation_id}})"
        f"-[rels*1..{bound}]-(n:{ENTITY_LABEL}) "
        "WHERE ALL(r IN rels WHERE r.confidence >= $min_confidence) "
        "AND ALL(x IN nodes(p) WHERE x.investigation_id = $investigation_id "
        "AND (x.id = $entity_id OR $types IS NULL OR x.type IN $types)) "
        "WITH n, min(length(p)) AS dist "
        "WHERE n.id <> $entity_id "
        f"RETURN {NODE_PROJECTION} AS node ORDER BY dist, n.id LIMIT $fetch"
    )


def subgraph_nodes_query() -> str:
    """Nodes of one investigation, filtered by type; with a confidence floor, nodes whose edges
    were all filtered out are dropped (nodes that never had an edge stay)."""
    return (
        f"MATCH (n:{ENTITY_LABEL} {{investigation_id: $investigation_id}}) "
        "WHERE ($types IS NULL OR n.type IN $types) "
        "AND (NOT EXISTS { (n)-[]-() } "
        "OR EXISTS { (n)-[r]-() WHERE r.confidence >= $min_confidence }) "
        f"RETURN {NODE_PROJECTION} AS node ORDER BY n.id LIMIT $fetch"
    )


def edges_among_query() -> str:
    """Qualifying edges whose two endpoints are both in `$ids`."""
    return (
        f"MATCH (a:{ENTITY_LABEL} {{investigation_id: $investigation_id}})-[r]->"
        f"(b:{ENTITY_LABEL} {{investigation_id: $investigation_id}}) "
        "WHERE a.id IN $ids AND b.id IN $ids AND r.confidence >= $min_confidence "
        "RETURN r.id AS id, type(r) AS type, a.id AS source, b.id AS target, "
        "r.confidence AS confidence, r.provenance_kind AS provenance_kind "
        "ORDER BY r.id"
    )


def shortest_path_query(max_depth: int) -> str:
    bound = _bound(max_depth)
    return (
        f"MATCH (a:{ENTITY_LABEL} {{id: $a, investigation_id: $investigation_id}}), "
        f"(b:{ENTITY_LABEL} {{id: $b, investigation_id: $investigation_id}}) "
        f"MATCH p = shortestPath((a)-[*..{bound}]-(b)) "
        "RETURN [n IN nodes(p) | n {.id, .type, .value, .is_synthetic, .sources}] AS nodes, "
        "[r IN relationships(p) | {id: r.id, type: type(r), source: startNode(r).id, "
        "target: endNode(r).id, confidence: r.confidence, "
        "provenance_kind: r.provenance_kind}] AS edges LIMIT 1"
    )
