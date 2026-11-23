"""CorrelationService on SQLite: persistence, graph outbox, idempotency, retraction."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest

from app.collectors.resilience import CollectorOutcome
from app.core.config import AppConfig, EntityResolutionSection
from app.db.uow import UnitOfWork
from app.domain import (
    EntityType,
    Finding,
    FindingType,
    ProvenanceKind,
    RelationType,
    Target,
    TargetType,
)
from app.domain.entity import Conflict
from app.domain.enums import CollectorRunStatus
from app.domain.records import Entity, Relationship
from app.schemas.investigation import TargetCreate
from app.scoring.confidence import CONFIDENCE_FACTORS_KEY, ConfidenceService
from app.services.correlation import (
    CORRELATION_RUN_ACTION,
    OP_DELETE_RELATIONSHIP,
    OP_UPSERT_ENTITY,
    OP_UPSERT_RELATIONSHIP,
    CorrelationService,
)
from app.services.errors import InvestigationClosedError, InvestigationNotFoundError
from app.services.investigations import InvestigationService
from app.services.persistence import FindingPersister
from tests.conftest import FIXED_NOW
from tests.fixtures.builders import make_source
from tests.unit.analyzers.builders import finding

FT = FindingType


@pytest.fixture
def cfg(app_config: AppConfig) -> EntityResolutionSection:
    return app_config.settings.entity_resolution


@pytest.fixture
def service(
    uow_factory: Callable[[], UnitOfWork], cfg: EntityResolutionSection
) -> CorrelationService:
    return CorrelationService(uow_factory, cfg, clock=lambda: FIXED_NOW)


async def new_investigation(service: InvestigationService) -> tuple[UUID, Target]:
    inv = await service.create("case", None)
    target = await service.add_target(
        inv.id, TargetCreate(type=TargetType.DOMAIN, value="example.com")
    )
    return inv.id, target


async def store(persister: FindingPersister, target: Target, findings: list[Finding]) -> None:
    sources = [make_source(name) for name in sorted({f.source for f in findings})]
    outcome = CollectorOutcome(
        collector="dns_records",
        target_id=target.id,
        status=CollectorRunStatus.SUCCESS,
        findings=findings,
        attempts=1,
        duration_seconds=0.1,
    )
    await persister.persist(outcome, sources)


def specs_example(inv: UUID, target: Target) -> list[Finding]:
    t = target.id
    return [
        finding(inv, FT.PERSON_NAME, "John Smith", source="user_seed", target_id=t),
        finding(inv, FT.EMAIL, "john.smith@gmail.com", source="gravatar", target_id=t),
        finding(inv, FT.USERNAME, "johnsmith", source="github", target_id=t),
        finding(inv, FT.DOMAIN, "example.com", source="dns", target_id=t),
        finding(
            inv,
            FT.IP_ADDRESS,
            "192.0.2.10",
            source="dns",
            target_id=t,
            collector="dns_records",
            hint=(EntityType.DOMAIN, "example.com", RelationType.RESOLVES_TO),
        ),
    ]


@dataclass(frozen=True)
class Snapshot:
    entities: list[Entity]
    relationships: list[Relationship]
    conflicts: list[Conflict]
    outbox: list[tuple[str, UUID]]


async def snapshot(uow_factory: Callable[[], UnitOfWork], inv: UUID) -> Snapshot:
    async with uow_factory() as uow:
        events = await uow.outbox.list_by_investigation(inv)
        return Snapshot(
            entities=await uow.entities.list_all(inv),
            relationships=await uow.relationships.list_all(inv),
            conflicts=await uow.conflicts.list_by_investigation(inv),
            outbox=[(e.operation, e.aggregate_id) for e in events],
        )


async def test_run_stores_entities_relationships_and_outbox(
    service: CorrelationService,
    investigation_service: InvestigationService,
    persister: FindingPersister,
    uow_factory: Callable[[], UnitOfWork],
) -> None:
    inv, target = await new_investigation(investigation_service)
    findings = specs_example(inv, target)
    await store(persister, target, findings)

    result = await service.run(inv)

    async with uow_factory() as uow:
        entities = await uow.entities.list_all(inv)
        relationships = await uow.relationships.list_all(inv)
        outbox = await uow.outbox.list_by_investigation(inv)
        audit = await uow.audit.latest_by_action(inv, CORRELATION_RUN_ACTION)

    assert {e.type for e in entities} == {
        EntityType.PERSON,
        EntityType.EMAIL,
        EntityType.USERNAME,
        EntityType.DOMAIN,
        EntityType.IP_ADDRESS,
    }
    by_value = {e.normalized_value: e for e in entities}
    assert by_value["example.com"].finding_ids == [findings[3].id]
    assert by_value["example.com"].sources == ["dns"]

    # the DNS-stated relation: observed, with its finding as evidence
    [resolves] = [r for r in relationships if r.type is RelationType.RESOLVES_TO]
    assert resolves.provenance_kind is ProvenanceKind.OBSERVED
    assert resolves.created_by == "collector:dns_records"
    assert resolves.finding_ids == [findings[4].id]
    assert [e.finding_id for e in resolves.evidence] == [findings[4].id]
    assert resolves.source_entity_id == by_value["example.com"].id
    assert resolves.target_entity_id == by_value["192.0.2.10"].id

    # the potential links: correlated inferences that carry their whole explanation
    possible = [r for r in relationships if r.type is RelationType.POSSIBLY_SAME_AS]
    assert possible
    for rel in possible:
        assert rel.provenance_kind is ProvenanceKind.CORRELATED
        assert rel.created_by == "correlation"
        assert rel.evidence
        explained = rel.metadata["match_score"]
        assert isinstance(explained, dict)
        assert set(explained) == {"features", "weights", "score"}
    assert len(relationships) == len(result.relationships)

    # one outbox event for every entity and relationship created
    assert sorted(e.operation for e in outbox) == sorted(
        [OP_UPSERT_ENTITY] * len(entities) + [OP_UPSERT_RELATIONSHIP] * len(relationships)
    )
    assert {e.aggregate_id for e in outbox} == {e.id for e in entities} | {
        r.id for r in relationships
    }
    assert all(e.processed_at is None for e in outbox)
    assert audit is not None
    assert audit.details["entities"] == len(entities)


async def test_running_twice_creates_nothing_new(
    service: CorrelationService,
    investigation_service: InvestigationService,
    persister: FindingPersister,
    uow_factory: Callable[[], UnitOfWork],
) -> None:
    inv, target = await new_investigation(investigation_service)
    await store(persister, target, specs_example(inv, target))

    first = await service.run(inv)
    after_first = await snapshot(uow_factory, inv)
    second = await service.run(inv)
    after_second = await snapshot(uow_factory, inv)

    assert after_second == after_first  # same rows, same ids, same content, same outbox
    assert [r.id for r in second.relationships] == [r.id for r in first.relationships]
    assert len(after_second.entities) == 5


async def test_a_new_finding_only_adds_or_updates_what_it_touches(
    service: CorrelationService,
    investigation_service: InvestigationService,
    persister: FindingPersister,
    uow_factory: Callable[[], UnitOfWork],
) -> None:
    inv, target = await new_investigation(investigation_service)
    await store(persister, target, specs_example(inv, target))
    await service.run(inv)
    before = await snapshot(uow_factory, inv)

    # a second source confirms the domain, a third finding appears
    await store(
        persister,
        target,
        [
            finding(inv, FT.DOMAIN, "example.com", source="crtsh", target_id=target.id),
            finding(inv, FT.SUBDOMAIN, "www.example.com", source="crtsh", target_id=target.id),
        ],
    )
    await service.run(inv)
    after = await snapshot(uow_factory, inv)

    assert len(after.entities) == len(before.entities) + 1
    new_events = after.outbox[len(before.outbox) :]
    assert len(new_events) == 2  # the new subdomain + the domain that gained a finding/source
    domain = next(e for e in after.entities if e.normalized_value == "example.com")
    assert domain.sources == ["crtsh", "dns"]
    assert len(domain.finding_ids) == 2
    assert len(domain.corroborated_by) == 2  # each of the two findings names the other


async def test_conflicts_are_persisted_once_with_every_finding(
    service: CorrelationService,
    investigation_service: InvestigationService,
    persister: FindingPersister,
    uow_factory: Callable[[], UnitOfWork],
) -> None:
    inv, target = await new_investigation(investigation_service)
    a = finding(
        inv,
        FT.DOMAIN_REGISTRATION,
        "example.com",
        source="rdap",
        target_id=target.id,
        metadata={"registrar": "Example Registrar, Inc."},
    )
    b = finding(
        inv,
        FT.DOMAIN_REGISTRATION,
        "example.com",
        source="whois_mirror",
        target_id=target.id,
        metadata={"registrar": "Other Registrar LLC"},
    )
    await store(persister, target, [a, b])

    await service.run(inv)
    await service.run(inv)

    async with uow_factory() as uow:
        [conflict] = await uow.conflicts.list_by_investigation(inv)
        [entity] = await uow.entities.list_all(inv)
    assert conflict.attribute == "registrar"
    assert set(conflict.finding_ids) == {a.id, b.id}
    assert conflict.entity_id == entity.id
    registration_ids = entity.attributes["domain_registration"]
    assert isinstance(registration_ids, list)
    assert set(registration_ids) == {str(a.id), str(b.id)}


async def test_a_stricter_threshold_retracts_the_link_and_queues_its_removal(
    investigation_service: InvestigationService,
    persister: FindingPersister,
    uow_factory: Callable[[], UnitOfWork],
    cfg: EntityResolutionSection,
) -> None:
    inv, target = await new_investigation(investigation_service)
    await store(persister, target, specs_example(inv, target))
    await CorrelationService(uow_factory, cfg, clock=lambda: FIXED_NOW).run(inv)
    before = await snapshot(uow_factory, inv)
    assert any(r.type is RelationType.POSSIBLY_SAME_AS for r in before.relationships)

    strict = cfg.model_copy(update={"link_threshold": 0.999, "review_threshold": 0.99})
    await CorrelationService(uow_factory, strict, clock=lambda: FIXED_NOW).run(inv)
    after = await snapshot(uow_factory, inv)

    kinds = {r.type for r in after.relationships}
    assert RelationType.POSSIBLY_SAME_AS not in kinds
    assert RelationType.RESOLVES_TO in kinds  # stated facts are never retracted
    assert any(op == OP_DELETE_RELATIONSHIP for op, _ in after.outbox)
    assert len(after.entities) == len(before.entities)


async def test_unknown_and_closed_investigations_are_rejected(
    service: CorrelationService, investigation_service: InvestigationService
) -> None:
    with pytest.raises(InvestigationNotFoundError):
        await service.run(uuid4())
    inv, _ = await new_investigation(investigation_service)
    await investigation_service.close(inv)
    with pytest.raises(InvestigationClosedError):
        await service.run(inv)


async def test_an_investigation_without_findings_is_a_noop(
    service: CorrelationService, investigation_service: InvestigationService
) -> None:
    inv, _ = await new_investigation(investigation_service)
    result = await service.run(inv)
    assert result.relationships == []
    assert result.conflicts == []
    assert result.corroborations == {}


async def test_the_confidence_step_does_not_make_the_next_correlation_rewrite_rows(
    service: CorrelationService,
    app_config: AppConfig,
    investigation_service: InvestigationService,
    persister: FindingPersister,
    uow_factory: Callable[[], UnitOfWork],
) -> None:
    """Phase 7 stores `confidence` and `confidence_factors` on what correlation wrote. Those are
    recomputed every run; they must not make the stored rows look different (review 1, M6)."""
    inv, target = await new_investigation(investigation_service)
    await store(persister, target, specs_example(inv, target))
    confidence = ConfidenceService(uow_factory, app_config.scoring, clock=lambda: FIXED_NOW)

    await service.run(inv)
    await confidence.run(inv)
    after_confidence = await snapshot(uow_factory, inv)
    assert after_confidence.relationships
    assert all(CONFIDENCE_FACTORS_KEY in r.metadata for r in after_confidence.relationships)

    await service.run(inv)  # same findings

    after_second = await snapshot(uow_factory, inv)
    assert after_second == after_confidence  # nothing rewritten, nothing re-queued for the graph
    async with uow_factory() as uow:
        events, _ = await uow.audit.search(limit=50, action=CORRELATION_RUN_ACTION)
    written = [e.details["written"] for e in events]
    assert len(written) == 2
    assert {"entities": 0, "relationships": 0, "conflicts": 0} in written  # the second run
