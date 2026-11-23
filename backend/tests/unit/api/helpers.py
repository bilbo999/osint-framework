"""Small request helpers shared by the API tests."""

from __future__ import annotations

from typing import Any

from httpx import AsyncClient

API = "/api/v1"


async def new_investigation(
    client: AsyncClient, name: str = "case", **extra: Any
) -> dict[str, Any]:
    response = await client.post(f"{API}/investigations", json={"name": name, **extra})
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def add_target(
    client: AsyncClient, investigation_id: str, value: str = "example.com", type_: str = "domain"
) -> dict[str, Any]:
    response = await client.post(
        f"{API}/targets", json={"investigation_id": investigation_id, "type": type_, "value": value}
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def scan(
    client: AsyncClient, investigation_id: str, collectors: list[str] | None = None
) -> dict[str, Any]:
    payload = {"collectors": collectors} if collectors else None
    response = await client.post(f"{API}/investigations/{investigation_id}/scan", json=payload)
    assert response.status_code == 202, response.text
    body: dict[str, Any] = response.json()
    return body


async def scanned_investigation(client: AsyncClient) -> dict[str, Any]:
    """An investigation with one domain target that has been scanned by the fake collectors."""
    investigation = await new_investigation(client, "scanned")
    target = await add_target(client, investigation["id"])
    await scan(client, investigation["id"], ["echo"])
    return {"investigation": investigation, "target": target}


async def seed_relationship(
    api: Any, investigation_id: str, *, provenance: str = "CORRELATED"
) -> dict[str, Any]:
    """Add a second entity and a relationship between it and the scanned one; project the graph."""
    from uuid import UUID

    from app.domain.entity import RelationshipEvidence
    from app.domain.enums import EntityType, ProvenanceKind, RelationType
    from app.domain.records import Entity, Relationship

    key = UUID(investigation_id)
    async with api.uow_factory() as uow:
        existing = (await uow.entities.list_all(key))[0]
        other = Entity(
            investigation_id=key,
            type=EntityType.IP_ADDRESS,
            normalized_value="192.0.2.10",
            confidence=0.8,
            finding_ids=list(existing.finding_ids),
            sources=["fake_source"],
            is_synthetic=True,
        )
        await uow.entities.add(other)
        relationship = Relationship(
            investigation_id=key,
            source_entity_id=existing.id,
            target_entity_id=other.id,
            type=RelationType.RESOLVES_TO,
            confidence=0.7,
            provenance_kind=ProvenanceKind(provenance),
            finding_ids=list(existing.finding_ids),
            evidence=[
                RelationshipEvidence(finding_id=existing.finding_ids[0], role="subject", weight=1.0)
            ],
            created_by="correlation",
        )
        await uow.relationships.add(relationship)
        await uow.commit()
        entities = await uow.entities.list_all(key)
        relationships = await uow.relationships.list_all(key)
    await api.graph.upsert_entities(entities)
    await api.graph.upsert_relationships(relationships)
    return {
        "source": str(existing.id),
        "target": str(other.id),
        "relationship": str(relationship.id),
    }
