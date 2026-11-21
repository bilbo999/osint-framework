from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.domain import EntityType, ProvenanceKind, RelationType
from app.domain.entity import (
    MATCH_SCORE_KEY,
    Conflict,
    Relationship,
    RelationshipEvidence,
    conflict_id,
    entity_id,
    relationship_id,
)

INV = uuid4()
A, B = uuid4(), uuid4()


def evidence() -> list[RelationshipEvidence]:
    return [RelationshipEvidence(finding_id=uuid4(), role="hint", weight=0.9)]


def relationship(**overrides: object) -> Relationship:
    data: dict[str, object] = {
        "id": uuid4(),
        "investigation_id": INV,
        "type": RelationType.RESOLVES_TO,
        "source_entity_id": A,
        "target_entity_id": B,
        "confidence": 0.9,
        "provenance_kind": ProvenanceKind.OBSERVED,
        "evidence": evidence(),
        "created_by": "collector:dns_records",
    }
    data.update(overrides)
    return Relationship(**data)  # type: ignore[arg-type]


def test_ids_are_deterministic_and_depend_on_every_part_of_the_key() -> None:
    base = entity_id(INV, EntityType.DOMAIN, "example.com")
    assert base == entity_id(INV, EntityType.DOMAIN, "example.com")
    assert base != entity_id(uuid4(), EntityType.DOMAIN, "example.com")
    assert base != entity_id(INV, EntityType.SUBDOMAIN, "example.com")
    assert base != entity_id(INV, EntityType.DOMAIN, "example.org")
    assert base != entity_id(INV, EntityType.DOMAIN, "example.com", source="dns")
    assert base != entity_id(INV, EntityType.DOMAIN, "example.com", synthetic=True)
    edge = relationship_id(INV, A, B, RelationType.RESOLVES_TO)
    assert edge == relationship_id(INV, A, B, RelationType.RESOLVES_TO)
    assert edge != relationship_id(INV, B, A, RelationType.RESOLVES_TO)
    assert conflict_id(INV, A, "registrar") != conflict_id(INV, A, "asn")


def test_a_relationship_needs_evidence() -> None:
    with pytest.raises(ValidationError):
        relationship(evidence=[])


def test_correlation_never_produces_observed() -> None:
    with pytest.raises(ValidationError, match="never OBSERVED"):
        relationship(created_by="correlation", provenance_kind=ProvenanceKind.OBSERVED)


@pytest.mark.parametrize("kind", [ProvenanceKind.CORRELATED, ProvenanceKind.INFERRED])
def test_collectors_cannot_emit_inferences(kind: ProvenanceKind) -> None:
    with pytest.raises(ValidationError, match="OBSERVED or DERIVED"):
        relationship(created_by="collector:dns_records", provenance_kind=kind)


def test_possibly_same_as_is_always_correlated_and_explained() -> None:
    explained = {MATCH_SCORE_KEY: {"features": {}, "weights": {}, "score": 0.8}}
    ok = relationship(
        type=RelationType.POSSIBLY_SAME_AS,
        created_by="correlation",
        provenance_kind=ProvenanceKind.CORRELATED,
        metadata=explained,
    )
    assert ok.provenance_kind is ProvenanceKind.CORRELATED
    with pytest.raises(ValidationError, match="always CORRELATED"):
        relationship(
            type=RelationType.POSSIBLY_SAME_AS,
            created_by="correlation",
            provenance_kind=ProvenanceKind.INFERRED,
            metadata=explained,
        )
    with pytest.raises(ValidationError, match="match_score"):
        relationship(
            type=RelationType.POSSIBLY_SAME_AS,
            created_by="correlation",
            provenance_kind=ProvenanceKind.CORRELATED,
        )


def test_no_self_loops_and_bounded_confidence() -> None:
    with pytest.raises(ValidationError):
        relationship(target_entity_id=A)
    with pytest.raises(ValidationError):
        relationship(confidence=1.5)


def test_a_conflict_keeps_at_least_two_values() -> None:
    f1, f2 = uuid4(), uuid4()
    conflict = Conflict(
        id=uuid4(),
        investigation_id=INV,
        entity_id=A,
        attribute="registrar",
        values={"X": [f1], "Y": [f2]},
    )
    assert set(conflict.finding_ids) == {f1, f2}
    with pytest.raises(ValidationError):
        Conflict(id=uuid4(), investigation_id=INV, entity_id=A, attribute="r", values={"X": [f1]})
    with pytest.raises(ValidationError):
        Conflict(
            id=uuid4(),
            investigation_id=INV,
            entity_id=A,
            attribute="r",
            values={"X": [f1], "Y": []},
        )
