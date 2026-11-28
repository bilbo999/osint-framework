"""CorrelationService: load findings, resolve entities, correlate, persist (+ graph outbox).

Idempotent: entity, relationship and conflict ids are deterministic (see app.domain.entity),
so a second run over the same findings finds every row already stored and changes nothing; it
only writes what is new or different, and every write also queues a `graph_outbox` event
(ADR-004) in the same transaction. What the confidence step (Phase 7) stores afterwards, the
`confidence` of entities and relationships and `metadata.confidence_factors`, is not part of the
comparison: it is recomputed on every run, so it must not make a stored row look "different".
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

import structlog
from pydantic import JsonValue

from app.analyzers.correlation import CorrelationEngine, CorrelationResult
from app.analyzers.entity_resolution import EntityResolver, ResolutionResult
from app.core.config import EntityResolutionSection
from app.db.uow import UnitOfWork
from app.domain import entity as dom
from app.domain.enums import InvestigationStatus, RelationType
from app.domain.errors import InvestigationClosedError, InvestigationNotFoundError
from app.domain.finding import Finding
from app.domain.records import (
    CORRELATION_RUN_ACTION,
    AuditEvent,
    Entity,
    OutboxEvent,
    Relationship,
)
from app.repositories.outbox import (
    OP_DELETE_ENTITY,
    OP_DELETE_RELATIONSHIP,
    OP_UPSERT_ENTITY,
    OP_UPSERT_RELATIONSHIP,
    entity_upsert_event,
    relationship_upsert_event,
)
from app.scoring.confidence import CONFIDENCE_FACTORS_KEY

log = structlog.get_logger(__name__)


__all__ = [
    "CORRELATION_RUN_ACTION",
    "OP_DELETE_ENTITY",
    "OP_DELETE_RELATIONSHIP",
    "OP_UPSERT_ENTITY",
    "OP_UPSERT_RELATIONSHIP",
    "CorrelationRunner",
    "CorrelationService",
]


class CorrelationRunner(Protocol):
    """What the orchestrator needs from the correlation."""

    async def run(self, investigation_id: UUID) -> CorrelationResult: ...


def _utc_now() -> datetime:
    return datetime.now(UTC)


class CorrelationService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        cfg: EntityResolutionSection,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._uow_factory = uow_factory
        self._resolver = EntityResolver(cfg)
        self._engine = CorrelationEngine(cfg)
        self._clock = clock

    async def run(self, investigation_id: UUID) -> CorrelationResult:
        """Correlate every finding of the investigation and store the outcome."""
        now = self._clock()
        async with self._uow_factory() as uow:
            investigation = await uow.investigations.get(investigation_id)
            if investigation is None:
                raise InvestigationNotFoundError(investigation_id)
            if investigation.status is InvestigationStatus.CLOSED:
                raise InvestigationClosedError(investigation_id)
            findings = await uow.findings.list_all(investigation_id)
            targets = {t.id: t for t in await uow.targets.list_by_investigation(investigation_id)}

            resolution = self._resolver.resolve(findings, targets)
            result = self._engine.correlate(findings, resolution)

            counts = {
                "entities": await self._store_entities(
                    uow, investigation_id, findings, resolution, result, now
                ),
                "relationships": await self._store_relationships(
                    uow, investigation_id, result, now
                ),
                "conflicts": await self._store_conflicts(uow, investigation_id, result, now),
            }
            await uow.audit.add(
                AuditEvent(
                    investigation_id=investigation_id,
                    action=CORRELATION_RUN_ACTION,
                    entity_type="investigation",
                    entity_id=investigation_id,
                    details={
                        "findings": len(findings),
                        "entities": len(resolution.entities),
                        "relationships": len(result.relationships),
                        "candidates": len(resolution.candidates),
                        "conflicts": len(result.conflicts),
                        "written": dict(counts),
                    },
                    created_at=now,
                )
            )
            await uow.commit()
        log.info(
            "correlation_finished",
            entities=len(resolution.entities),
            relationships=len(result.relationships),
            candidates=len(resolution.candidates),
            corroborated_findings=len(result.corroborations),
            conflicts=len(result.conflicts),
            written=counts,
        )
        return result

    # ------------------------------------------------------------------------ entities
    async def _store_entities(
        self,
        uow: UnitOfWork,
        investigation_id: UUID,
        findings: list[Finding],
        resolution: ResolutionResult,
        result: CorrelationResult,
        now: datetime,
    ) -> int:
        stored = {e.id: e for e in await uow.entities.list_all(investigation_id)}
        confidence_of = {f.id: f.confidence for f in findings}
        corroborated: dict[UUID, dict[str, list[UUID]]] = defaultdict(dict)
        for finding_id, others in result.corroborations.items():
            owner = resolution.finding_entity.get(finding_id) or resolution.finding_subject.get(
                finding_id
            )
            if owner is not None:
                corroborated[owner][str(finding_id)] = others

        written = 0
        for entity in resolution.entities:
            previous = stored.get(entity.id)
            record = _entity_record(
                entity,
                confidence_of,
                corroborated.get(entity.id, {}),
                created_at=previous.created_at if previous else now,
                updated_at=now,
            )
            if previous is None:
                await uow.entities.add(record)
            elif _entity_content(previous) == _entity_content(record):
                continue
            else:
                await uow.entities.update(record)
            await uow.outbox.add(entity_upsert_event(record, now))
            written += 1

        # An entity no finding produces any more (its target was removed) is retracted, with its
        # relationships (database cascade); the graph is told with the same outbox mechanism.
        fresh = {e.id for e in resolution.entities}
        for entity_id in sorted(stored.keys() - fresh, key=str):
            await uow.entities.delete(entity_id)
            await uow.outbox.add(
                OutboxEvent(
                    operation=OP_DELETE_ENTITY,
                    aggregate_type="entity",
                    aggregate_id=entity_id,
                    investigation_id=investigation_id,
                    created_at=now,
                )
            )
            written += 1
        return written

    # -------------------------------------------------------------------- relationships
    async def _store_relationships(
        self, uow: UnitOfWork, investigation_id: UUID, result: CorrelationResult, now: datetime
    ) -> int:
        stored = {r.id: r for r in await uow.relationships.list_all(investigation_id)}
        written = 0
        for relationship in result.relationships:
            previous = stored.get(relationship.id)
            record = _relationship_record(
                relationship, created_at=previous.created_at if previous else now
            )
            if previous is None:
                await uow.relationships.add(record)
            elif _relationship_content(previous) == _relationship_content(record):
                continue
            else:
                await uow.relationships.update(record)
            await uow.outbox.add(relationship_upsert_event(record, now))
            written += 1

        # A POSSIBLY_SAME_AS no longer produced (e.g. a stricter link_threshold) is retracted.
        fresh = {r.id for r in result.relationships}
        for relationship_id, previous in stored.items():
            if (
                relationship_id not in fresh
                and previous.type is RelationType.POSSIBLY_SAME_AS
                and previous.created_by == dom.CORRELATION_ACTOR
            ):
                await uow.relationships.delete(relationship_id)
                await uow.outbox.add(
                    OutboxEvent(
                        operation=OP_DELETE_RELATIONSHIP,
                        aggregate_type="relationship",
                        aggregate_id=relationship_id,
                        investigation_id=investigation_id,
                        created_at=now,
                    )
                )
                written += 1
        return written

    # ---------------------------------------------------------------------- conflicts
    @staticmethod
    async def _store_conflicts(
        uow: UnitOfWork, investigation_id: UUID, result: CorrelationResult, now: datetime
    ) -> int:
        stored = {c.id: c for c in await uow.conflicts.list_by_investigation(investigation_id)}
        written = 0
        for conflict in result.conflicts:
            previous = stored.get(conflict.id)
            if previous is None:
                await uow.conflicts.add(conflict, now=now)
            elif previous.values != conflict.values:
                await uow.conflicts.update_values(conflict, now=now)
            else:
                continue
            written += 1
        fresh = {c.id for c in result.conflicts}
        for conflict_id in stored.keys() - fresh:
            await uow.conflicts.delete(conflict_id)
            written += 1
        return written


def _entity_content(entity: Entity) -> dict[str, object]:
    """What correlation decides about an entity (not its timestamps nor the Phase 7 confidence)."""
    return entity.model_dump(exclude={"updated_at", "confidence"})


def _relationship_content(relationship: Relationship) -> dict[str, object]:
    """What correlation decides about a relationship (not the Phase 7 confidence and factors)."""
    content = relationship.model_dump(exclude={"confidence", "metadata"})
    content["metadata"] = {
        key: value for key, value in relationship.metadata.items() if key != CONFIDENCE_FACTORS_KEY
    }
    return content


def _entity_record(
    entity: dom.Entity,
    confidence_of: Mapping[UUID, float],
    corroborated_by: dict[str, list[UUID]],
    *,
    created_at: datetime,
    updated_at: datetime,
) -> Entity:
    attributes: dict[str, JsonValue] = {
        key: [str(fid) for fid in ids] for key, ids in sorted(entity.attributes.items())
    }
    related = [*entity.finding_ids, *(fid for ids in entity.attributes.values() for fid in ids)]
    confidences = [confidence_of[fid] for fid in related if fid in confidence_of]
    return Entity(
        id=entity.id,
        investigation_id=entity.investigation_id,
        type=entity.type,
        normalized_value=entity.normalized_value,
        display_name=entity.display_value,
        confidence=max(confidences, default=1.0),  # provisional; Phase 7 recomputes it
        attributes=attributes,
        finding_ids=list(entity.finding_ids),
        sources=sorted(entity.sources),
        is_synthetic=entity.is_synthetic,
        corroborated_by=corroborated_by,
        created_at=created_at,
        updated_at=updated_at,
    )


def _relationship_record(relationship: dom.Relationship, *, created_at: datetime) -> Relationship:
    return Relationship(
        id=relationship.id,
        investigation_id=relationship.investigation_id,
        source_entity_id=relationship.source_entity_id,
        target_entity_id=relationship.target_entity_id,
        type=relationship.type,
        confidence=relationship.confidence,
        provenance_kind=relationship.provenance_kind,
        finding_ids=list(dict.fromkeys(e.finding_id for e in relationship.evidence)),
        evidence=list(relationship.evidence),
        created_by=relationship.created_by,
        metadata=relationship.metadata,
        created_at=created_at,
    )
