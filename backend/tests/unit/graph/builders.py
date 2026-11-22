"""Builders for graph tests: a small, deterministic investigation graph (reserved values only)."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from app.domain import EntityType, ProvenanceKind, RelationType
from app.domain.entity import entity_id, relationship_id
from app.domain.records import Entity, Relationship
from tests.conftest import FIXED_NOW


def make_entity(
    investigation_id: UUID,
    entity_type: EntityType,
    value: str,
    *,
    sources: list[str] | None = None,
    synthetic: bool = False,
) -> Entity:
    return Entity(
        id=entity_id(investigation_id, entity_type, value, synthetic=synthetic),
        investigation_id=investigation_id,
        type=entity_type,
        normalized_value=value,
        sources=sources or ["dns"],
        is_synthetic=synthetic,
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )


def make_relationship(
    source: Entity,
    target: Entity,
    relation_type: RelationType,
    confidence: float = 0.9,
    provenance: ProvenanceKind = ProvenanceKind.DERIVED,
) -> Relationship:
    return Relationship(
        id=relationship_id(source.investigation_id, source.id, target.id, relation_type),
        investigation_id=source.investigation_id,
        source_entity_id=source.id,
        target_entity_id=target.id,
        type=relation_type,
        confidence=confidence,
        provenance_kind=provenance,
        created_at=FIXED_NOW,
    )


@dataclass
class Sample:
    """person -OWNS-> domain -RESOLVES_TO-> ip1
                     |-HAS_SUBDOMAIN-> sub -RESOLVES_TO(0.6)-> ip2 -ANNOUNCED_BY-> asn
    person -ASSOCIATED_WITH(0.6)-> org        lonely (no edges)
    """

    investigation_id: UUID
    person: Entity
    domain: Entity
    ip1: Entity
    sub: Entity
    ip2: Entity
    asn: Entity
    org: Entity
    lonely: Entity
    entities: list[Entity]
    relationships: list[Relationship]


def make_sample(investigation_id: UUID) -> Sample:
    def e(t: EntityType, v: str) -> Entity:
        return make_entity(investigation_id, t, v)

    person = e(EntityType.PERSON, "Jane Doe")
    domain = e(EntityType.DOMAIN, "example.com")
    ip1 = e(EntityType.IP_ADDRESS, "192.0.2.1")
    sub = e(EntityType.SUBDOMAIN, "www.example.com")
    ip2 = e(EntityType.IP_ADDRESS, "192.0.2.2")
    asn = e(EntityType.AUTONOMOUS_SYSTEM, "AS64496")
    org = e(EntityType.ORGANIZATION, "Example Org")
    lonely = e(EntityType.USERNAME, "janedoe")
    rels = [
        make_relationship(person, domain, RelationType.OWNS, 0.8),
        make_relationship(domain, ip1, RelationType.RESOLVES_TO, 0.9),
        make_relationship(domain, sub, RelationType.HAS_SUBDOMAIN, 0.9),
        make_relationship(sub, ip2, RelationType.RESOLVES_TO, 0.6),
        make_relationship(ip2, asn, RelationType.ANNOUNCED_BY, 0.9),
        make_relationship(
            person, org, RelationType.ASSOCIATED_WITH, 0.6, ProvenanceKind.CORRELATED
        ),
    ]
    return Sample(
        investigation_id,
        person,
        domain,
        ip1,
        sub,
        ip2,
        asn,
        org,
        lonely,
        [person, domain, ip1, sub, ip2, asn, org, lonely],
        rels,
    )
