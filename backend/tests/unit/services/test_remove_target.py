"""M4: removing a target removes what came from it, and everything derived is recomputed."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

import pytest

from app.collectors.base import Collector, CollectorDependencies
from app.collectors.registry import CollectorRegistry
from app.collectors.resilience import (
    CircuitBreakerRegistry,
    DefaultResilientExecutor,
    InMemoryRateLimiter,
)
from app.core.config import AppConfig
from app.db.uow import UnitOfWork
from app.domain import Finding, FindingType, InvestigationStatus, Target, TargetType
from app.domain.errors import InvestigationBusyError
from app.domain.score import ExposureScore
from app.graph.store import GraphNode, InMemoryGraphStore
from app.graph.sync import OP_DELETE_ENTITY, GraphSyncService
from app.schemas.investigation import TargetCreate
from app.scoring.confidence import ConfidenceService
from app.scoring.exposure import ExposureService
from app.services.analysis import AnalysisPipeline
from app.services.correlation import CorrelationService
from app.services.investigations import InvestigationService
from app.services.orchestrator import InvestigationOrchestrator
from app.services.persistence import FindingPersister
from tests.conftest import FIXED_NOW
from tests.fixtures.fakes import FakeClock, execution_config, make_collector, observed

IPS = {"one.example.com": "192.0.2.1", "two.example.com": "192.0.2.2"}


async def resolves(collector: Collector, target: Target) -> list[Finding]:
    return [observed(collector, target, IPS[target.value], FindingType.IP_ADDRESS)]


@dataclass
class Case:
    service: InvestigationService
    orchestrator: InvestigationOrchestrator
    uow_factory: Callable[[], UnitOfWork]
    investigation_id: UUID
    first: Target
    second: Target
    analysis: AnalysisPipeline

    async def findings(self) -> list[Finding]:
        async with self.uow_factory() as uow:
            return await uow.findings.list_all(self.investigation_id)

    async def score(self) -> ExposureScore:
        async with self.uow_factory() as uow:
            score = await uow.scores.latest_exposure(self.investigation_id)
        assert score is not None
        return score


@pytest.fixture
async def case(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    persister: FindingPersister,
) -> Case:
    registry = CollectorRegistry()
    registry.register(
        make_collector("resolver", resolves, types=frozenset({FindingType.IP_ADDRESS}))
    )
    config = execution_config(app_config)

    correlation = CorrelationService(
        uow_factory, app_config.settings.entity_resolution, clock=lambda: FIXED_NOW
    )
    confidence = ConfidenceService(uow_factory, app_config.scoring, clock=lambda: FIXED_NOW)
    ticks = iter(range(1, 1000))
    exposure = ExposureService(
        uow_factory,
        app_config.scoring,
        app_config.scoring_hash,
        lambda: FIXED_NOW + timedelta(seconds=next(ticks)),  # each score is "later" than the last
        discoverable=registry.discoverable_types(),
    )
    analysis = AnalysisPipeline(correlation, confidence, exposure)
    service = InvestigationService(uow_factory, clock=lambda: FIXED_NOW, analysis=analysis)
    orchestrator = InvestigationOrchestrator(
        registry=registry,
        executor=DefaultResilientExecutor(
            InMemoryRateLimiter(), CircuitBreakerRegistry(), sleep=FakeClock().sleep
        ),
        persister=persister,
        uow_factory=uow_factory,
        deps_factory=lambda cls: CollectorDependencies(clock=lambda: FIXED_NOW),
        config=config,
        clock=lambda: FIXED_NOW,
        correlation=correlation,
        confidence=confidence,
        exposure=exposure,
    )
    investigation = await service.create("case", None)
    first = await service.add_target(
        investigation.id, TargetCreate(type=TargetType.DOMAIN, value="one.example.com")
    )
    second = await service.add_target(
        investigation.id, TargetCreate(type=TargetType.DOMAIN, value="two.example.com")
    )
    result = Case(service, orchestrator, uow_factory, investigation.id, first, second, analysis)
    assert await orchestrator.run(investigation.id) is InvestigationStatus.COMPLETED
    return result


async def test_removing_a_target_removes_its_findings_and_evidence_and_keeps_the_rest(
    case: Case,
) -> None:
    before = await case.findings()
    assert {f.value for f in before if f.type is FindingType.IP_ADDRESS} == set(IPS.values())

    await case.service.remove_target(case.investigation_id, case.first.id)

    after = await case.findings()
    assert {f.value for f in after if f.type is FindingType.IP_ADDRESS} == {"192.0.2.2"}
    assert all(f.target_id != case.first.id for f in after)
    assert all(f.target_id is not None for f in after)  # nothing is left orphaned
    async with case.uow_factory() as uow:
        evidence = await uow.evidence.list_by_investigation(case.investigation_id)
        targets = await uow.targets.list_by_investigation(case.investigation_id)
    kept = {f.evidence_id for f in after}
    assert {e.id for e in evidence} == kept
    assert case.first.id not in {t.id for t in targets}
    assert case.second.id in {t.id for t in targets}


async def test_pivot_children_go_with_their_parent(case: Case) -> None:
    async with case.uow_factory() as uow:
        children = [
            t
            for t in await uow.targets.list_by_investigation(case.investigation_id)
            if t.parent_target_id == case.first.id
        ]
    assert children  # the IP found for `one` was pivoted into a child target

    await case.service.remove_target(case.investigation_id, case.first.id)

    async with case.uow_factory() as uow:
        left = {t.id for t in await uow.targets.list_by_investigation(case.investigation_id)}
    assert not left & {c.id for c in children}
    assert case.second.id in left


async def test_entities_relationships_and_score_are_recomputed(case: Case) -> None:
    before = await case.score()
    async with case.uow_factory() as uow:
        entities_before = {
            e.normalized_value for e in await uow.entities.list_all(case.investigation_id)
        }
    assert {"192.0.2.1", "192.0.2.2"} <= entities_before
    assert before.total > 0

    await case.service.remove_target(case.investigation_id, case.first.id)

    async with case.uow_factory() as uow:
        entities_after = {
            e.normalized_value for e in await uow.entities.list_all(case.investigation_id)
        }
        history = await uow.scores.list_by_investigation(case.investigation_id)
    assert "192.0.2.1" not in entities_after  # the entity nothing produces any more is gone
    assert "192.0.2.2" in entities_after
    after = await case.score()
    assert after.total < before.total
    assert after.id != before.id  # a new score; the old one stays as history
    assert len(history) >= 2
    contributing = {c.finding_id for c in after.contributions}
    assert contributing <= {f.id for f in await case.findings()}


async def test_removing_every_target_leaves_an_empty_analysis(case: Case) -> None:
    await case.service.remove_target(case.investigation_id, case.first.id)
    await case.service.remove_target(case.investigation_id, case.second.id)

    assert await case.findings() == []
    assert (await case.score()).total == 0.0
    async with case.uow_factory() as uow:
        assert await uow.entities.list_all(case.investigation_id) == []


async def test_the_removal_is_audited_with_what_it_took(case: Case) -> None:
    await case.service.remove_target(case.investigation_id, case.first.id, actor="user:x")

    async with case.uow_factory() as uow:
        (event,) = [
            e
            for e in await uow.audit.list_by_investigation(case.investigation_id)
            if e.action == "target.removed"
        ]
    assert event.actor == "user:x"
    assert event.details["findings"] == 1  # the IP it resolved
    assert event.details["targets"] == 2  # the target and its pivot child
    assert event.entity_id == case.first.id


async def test_the_graph_is_told_to_drop_the_pruned_entities(
    case: Case, app_config: AppConfig
) -> None:
    store = InMemoryGraphStore()
    sync = GraphSyncService(case.uow_factory, store, app_config.settings.graph)
    await sync.drain()
    graph_before = {n.id for n in (await _all_nodes(store, case.investigation_id))}

    await case.service.remove_target(case.investigation_id, case.first.id)
    async with case.uow_factory() as uow:
        pending = [e.operation for e in await uow.outbox.list_pending()]
    assert OP_DELETE_ENTITY in pending
    await sync.drain()

    graph_after = {n.id for n in (await _all_nodes(store, case.investigation_id))}
    assert len(graph_after) == len(graph_before) - 1
    assert graph_after < graph_before


async def _all_nodes(store: InMemoryGraphStore, investigation_id: UUID) -> list[GraphNode]:
    return [n for inv, n in store._nodes.values() if inv == investigation_id]


async def test_it_is_refused_while_the_investigation_is_running(case: Case) -> None:
    async with case.uow_factory() as uow:
        await uow.investigations.set_status(
            case.investigation_id, InvestigationStatus.RUNNING, now=FIXED_NOW
        )
        await uow.commit()

    with pytest.raises(InvestigationBusyError):
        await case.service.remove_target(case.investigation_id, case.first.id)

    assert len(await case.findings()) > 0


async def test_without_an_analysis_pipeline_the_data_is_still_deleted(
    case: Case, uow_factory: Callable[[], UnitOfWork]
) -> None:
    plain = InvestigationService(uow_factory, clock=lambda: FIXED_NOW)

    await plain.remove_target(case.investigation_id, case.first.id)

    assert all(f.target_id != case.first.id for f in await case.findings())
