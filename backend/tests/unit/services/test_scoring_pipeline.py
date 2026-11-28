"""Phase 7 pipeline on SQLite: orchestrator -> correlation -> confidence -> exposure.

Fake collectors with real-looking sources (dns, rdap, hibp) feed the real services; nothing
touches the network.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import ClassVar
from uuid import UUID

import pytest
from structlog.testing import capture_logs

from app.collectors.base import Collector, CollectorDependencies
from app.collectors.registry import CollectorRegistry
from app.collectors.resilience import (
    CircuitBreakerRegistry,
    DefaultResilientExecutor,
    InMemoryRateLimiter,
)
from app.core.config import AppConfig
from app.db.uow import UnitOfWork
from app.domain import (
    CollectorRunStatus,
    EntityType,
    EvidenceKind,
    Finding,
    FindingType,
    InvestigationStatus,
    RateLimit,
    RelationHint,
    RelationType,
    Severity,
    Source,
    SourceKind,
    Target,
    TargetType,
)
from app.domain.enums import CoverageStatus
from app.domain.errors import InvestigationClosedError, InvestigationNotFoundError
from app.domain.finding import USER_SEED_ORIGIN
from app.domain.records import AuditEvent, CollectorRun
from app.schemas.investigation import TargetCreate
from app.scoring.confidence import CONFIDENCE_RUN_ACTION, ConfidenceService, ConfidenceSummary
from app.scoring.exposure import EXPOSURE_RUN_ACTION, ExposureService
from app.services.analysis import AnalysisPipeline
from app.services.correlation import CORRELATION_RUN_ACTION, CorrelationService
from app.services.investigations import InvestigationService
from app.services.orchestrator import InvestigationOrchestrator
from app.services.persistence import FindingPersister
from tests.conftest import FIXED_NOW
from tests.fixtures.fakes import FakeClock, Script, execution_config, make_collector

DNS = Source(name="dns", display_name="DNS", kind=SourceKind.DNS)
RDAP = Source(name="rdap", display_name="RDAP", kind=SourceKind.RDAP)
HIBP = Source(name="hibp", display_name="HIBP", kind=SourceKind.HTTP_API)
LOCAL = Source(name="local_parser", display_name="Local", kind=SourceKind.LOCAL_PARSER)

#: (type, value, metadata, relation hint) emitted by a scripted collector
Spec = tuple[FindingType, str, dict[str, object], RelationHint | None]


def spec(
    finding_type: FindingType,
    value: str,
    metadata: dict[str, object] | None = None,
    hint: RelationHint | None = None,
) -> Spec:
    return finding_type, value, metadata or {}, hint


def scripted(name: str, source: Source, specs: list[Spec], kind: EvidenceKind) -> type[Collector]:
    emitted_types = frozenset(s[0] for s in specs)

    class Scripted(Collector):
        name: ClassVar[str] = ""
        description: ClassVar[str] = "scripted"
        supported_targets: ClassVar[frozenset[TargetType]] = frozenset({TargetType.DOMAIN})
        rate_limit: ClassVar[RateLimit] = RateLimit(requests=1000, per_seconds=1)
        data_types: ClassVar[frozenset[FindingType]] = emitted_types

        async def collect(self, target: Target) -> list[Finding]:
            findings: list[Finding] = []
            for finding_type, value, metadata, hint in specs:
                evidence = self.new_evidence(
                    target, kind=kind, content=json.dumps({"v": value}), request_summary=value
                )
                findings.append(
                    self.new_finding(
                        target,
                        type=finding_type,
                        value=value,
                        raw_value={"v": value},
                        evidence=evidence,
                        relation_hint=hint,
                        metadata=metadata,  # type: ignore[arg-type]
                    )
                )
            return findings

    Scripted.name = name
    Scripted.source = source
    Scripted.__name__ = Scripted.__qualname__ = f"Scripted_{name}"
    return Scripted


EMAIL = "jroe@example.com"
RESOLVES = RelationHint(
    subject_type=EntityType.DOMAIN, subject_value="example.com", relation=RelationType.RESOLVES_TO
)


def collectors() -> list[type[Collector]]:
    return [
        scripted(
            "dns_like",
            DNS,
            [
                spec(FindingType.EMAIL, EMAIL),
                spec(FindingType.IP_ADDRESS, "192.0.2.10", hint=RESOLVES),
                spec(FindingType.DMARC_POLICY, "v=DMARC1; p=none", {"policy": "none"}),
                spec(FindingType.EMAIL, "me@example.com", {"origin": USER_SEED_ORIGIN}),
            ],
            EvidenceKind.DNS_RESPONSE,
        ),
        scripted(
            "rdap_like",
            RDAP,
            [spec(FindingType.EMAIL, EMAIL)],  # the same email from a second, independent source
            EvidenceKind.RDAP_RESPONSE,
        ),
        scripted(
            "hibp_like",
            HIBP,
            [
                spec(
                    FindingType.BREACH_EXPOSURE,
                    "ExampleBreach",
                    {"older_than_5_years": True},
                )
            ],
            EvidenceKind.API_RESPONSE,
        ),
    ]


class Spy:
    """Records the order in which the pipeline steps run; optionally fails."""

    def __init__(self, name: str, calls: list[str], *, fail: bool = False) -> None:
        self.name = name
        self.calls = calls
        self.fail = fail
        self.reference_at: list[datetime | None] = []

    async def run(self, investigation_id: UUID, reference_at: datetime | None = None) -> object:
        self.calls.append(self.name)
        self.reference_at.append(reference_at)
        if self.fail:
            raise RuntimeError("boom")
        return object()


class Clock:
    """A clock that advances 1 minute per reading, so consecutive scores never tie."""

    def __init__(self) -> None:
        self.now = FIXED_NOW

    def __call__(self):  # type: ignore[no-untyped-def]
        self.now += timedelta(minutes=1)
        return self.now


class Pipeline:
    def __init__(
        self,
        app_config: AppConfig,
        uow_factory: Callable[[], UnitOfWork],
        investigation_service: InvestigationService,
        persister: FindingPersister,
        specs: list[type[Collector]],
        *,
        confidence: object | None = None,
        exposure: object | None = None,
    ) -> None:
        registry = CollectorRegistry()
        for cls in specs:
            registry.register(cls)
        config = execution_config(app_config)
        self.discoverable = registry.discoverable_types()
        self.uow_factory = uow_factory
        self.service = investigation_service
        self.app_config = app_config
        self.orchestrator = InvestigationOrchestrator(
            registry=registry,
            executor=DefaultResilientExecutor(
                InMemoryRateLimiter(), CircuitBreakerRegistry(), sleep=FakeClock().sleep
            ),
            persister=persister,
            uow_factory=uow_factory,
            deps_factory=lambda cls: _deps(),
            config=config,
            clock=lambda: FIXED_NOW,
            correlation=CorrelationService(
                uow_factory, app_config.settings.entity_resolution, clock=lambda: FIXED_NOW
            ),
            confidence=confidence  # type: ignore[arg-type]
            or ConfidenceService(uow_factory, app_config.scoring, clock=lambda: FIXED_NOW),
            exposure=exposure  # type: ignore[arg-type]
            or ExposureService(
                uow_factory,
                app_config.scoring,
                app_config.scoring_hash,
                Clock(),
                discoverable=self.discoverable,
            ),
        )

    async def new_investigation(self) -> UUID:
        inv = await self.service.create("case", None)
        await self.service.add_target(
            inv.id, TargetCreate(type=TargetType.DOMAIN, value="example.com")
        )
        return inv.id


def _deps() -> CollectorDependencies:
    return CollectorDependencies(clock=lambda: FIXED_NOW)


@pytest.fixture
def pipeline(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    persister: FindingPersister,
) -> Pipeline:
    return Pipeline(app_config, uow_factory, investigation_service, persister, collectors())


# --------------------------------------------------------------------------------- tests
async def test_run_leaves_a_score_with_contributions_linked_to_real_findings(
    pipeline: Pipeline,
) -> None:
    inv = await pipeline.new_investigation()

    status = await pipeline.orchestrator.run(inv)

    assert status is InvestigationStatus.COMPLETED
    async with pipeline.uow_factory() as uow:
        score = await uow.scores.latest_exposure(inv)
        findings = {f.id: f for f in await uow.findings.list_all(inv)}
    assert score is not None
    assert score.scoring_hash == pipeline.app_config.scoring_hash
    assert score.scoring_version == pipeline.app_config.scoring.version
    assert score.is_synthetic is False
    assert score.contributions
    for contribution in score.contributions:
        assert contribution.finding_id in findings or contribution.relationship_id is not None
    by_rule = {c.rule_id: c for c in score.contributions}
    assert findings[by_rule["credential.breach"].finding_id].type is FindingType.BREACH_EXPOSURE  # type: ignore[index]
    assert "infrastructure.no_dmarc" in by_rule
    assert "historical.old_breach" in by_rule
    # explainability invariants on real data
    for cat in score.categories:
        assert sum(c.points for c in cat.contributions) == pytest.approx(cat.raw_points)
    assert score.total == pytest.approx(sum(c.score for c in score.categories))
    assert 0 <= score.total <= 100
    # ADR-029: normalized over what the three scripted collectors + the correlation can reach
    assert score.scale_version is not None
    assert score.attainable_max is not None
    assert score.normalized_total == pytest.approx(score.total / score.attainable_max * 100)
    assert score.normalized_total is not None
    assert 0 <= score.normalized_total <= 100
    assert all(c.snapshot is not None for c in score.contributions)
    assert score.reference_at == FIXED_NOW  # the orchestrator's single instant


async def test_user_seed_findings_do_not_score(pipeline: Pipeline) -> None:
    inv = await pipeline.new_investigation()
    await pipeline.orchestrator.run(inv)

    async with pipeline.uow_factory() as uow:
        score = await uow.scores.latest_exposure(inv)
        findings = {f.id: f for f in await uow.findings.list_all(inv)}
    assert score is not None

    seed_ids = {i for i, f in findings.items() if f.metadata.get("origin") == USER_SEED_ORIGIN}
    assert len(seed_ids) == 1
    assert not seed_ids & {c.finding_id for c in score.contributions}
    emails = [c for c in score.contributions if c.rule_id == "contact.email"]
    # jroe@example.com is reported by two sources: ONE exposure (ADR-024); the seed is left out
    assert len(emails) == 1


async def test_findings_get_recomputed_confidence_breakdown_and_severity(
    pipeline: Pipeline,
) -> None:
    inv = await pipeline.new_investigation()
    await pipeline.orchestrator.run(inv)

    async with pipeline.uow_factory() as uow:
        findings = await uow.findings.list_all(inv)
        scoring = await uow.findings.list_scoring(inv)
    provisional = pipeline.app_config.collectors.defaults.provisional_confidence

    by_value = {(f.source, f.normalized_value): f for f in findings}
    for finding in findings:
        stored = scoring[finding.id]
        assert stored.breakdown is not None
        assert stored.breakdown.value == finding.confidence
        assert set(stored.breakdown.factors) == set(pipeline.app_config.scoring.confidence.weights)
        assert finding.confidence != provisional  # the collector's placeholder is gone

    # the same email reported by dns and rdap is corroborated (2 of 3 sources); the lone IP is not
    email_dns = scoring[by_value[("dns", EMAIL)].id].breakdown
    ip = scoring[by_value[("dns", "192.0.2.10")].id].breakdown
    assert email_dns is not None
    assert ip is not None
    assert email_dns.factors["corroboration"] == pytest.approx(2 / 3)
    assert ip.factors["corroboration"] == pytest.approx(1 / 3)
    assert email_dns.factors["evidence_quality"] == 0.9  # dns_response
    assert scoring[by_value[("dns", EMAIL)].id].severity is Severity.MEDIUM
    assert scoring[by_value[("hibp", "ExampleBreach")].id].severity is Severity.HIGH
    assert scoring[by_value[("dns", "192.0.2.10")].id].severity is Severity.INFO  # default


async def test_relationship_and_entity_confidence_are_recomputed_and_queued_for_the_graph(
    pipeline: Pipeline,
) -> None:
    inv = await pipeline.new_investigation()
    await pipeline.orchestrator.run(inv)

    async with pipeline.uow_factory() as uow:
        relationships = await uow.relationships.list_all(inv)
        entities = await uow.entities.list_all(inv)
        findings = {f.id: f for f in await uow.findings.list_all(inv)}
        outbox = await uow.outbox.list_by_investigation(inv)

    resolves = [r for r in relationships if r.type is RelationType.RESOLVES_TO]
    assert len(resolves) == 1
    rel = resolves[0]
    factors = rel.metadata["confidence_factors"]
    assert isinstance(factors, dict)
    assert rel.confidence == factors["value"]
    assert rel.confidence <= 1.0
    # entities carry the strongest confidence among the findings that describe them
    for entity in entities:
        related = [findings[f].confidence for f in entity.finding_ids if f in findings]
        if related:
            assert entity.confidence == max(related)
    # the graph is told about the changed confidence (last event wins on re-read)
    assert any(e.aggregate_id == rel.id for e in outbox)


async def test_confidence_runs_after_correlation_and_before_exposure(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    persister: FindingPersister,
) -> None:
    calls: list[str] = []
    pipe = Pipeline(
        app_config,
        uow_factory,
        investigation_service,
        persister,
        collectors(),
        confidence=Spy("confidence", calls),
        exposure=Spy("exposure", calls),
    )
    pipe.orchestrator._correlation = Spy("correlation", calls)  # type: ignore[assignment]
    inv = await pipe.new_investigation()

    await pipe.orchestrator.run(inv)

    assert calls == ["correlation", "confidence", "exposure"]


async def test_audit_trail_records_every_step(pipeline: Pipeline) -> None:
    inv = await pipeline.new_investigation()
    await pipeline.orchestrator.run(inv)

    async with pipeline.uow_factory() as uow:
        actions = {e.action for e in await uow.audit.list_by_investigation(inv)}
    assert {CORRELATION_RUN_ACTION, CONFIDENCE_RUN_ACTION, EXPOSURE_RUN_ACTION} <= actions


async def test_a_failing_confidence_step_skips_the_exposure_and_keeps_the_status(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    persister: FindingPersister,
) -> None:
    calls: list[str] = []
    pipe = Pipeline(
        app_config,
        uow_factory,
        investigation_service,
        persister,
        collectors(),
        confidence=Spy("confidence", calls, fail=True),
        exposure=Spy("exposure", calls),
    )
    inv = await pipe.new_investigation()

    with capture_logs() as logs:
        status = await pipe.orchestrator.run(inv)

    assert status is InvestigationStatus.COMPLETED
    assert calls == ["confidence"]  # no score from provisional confidences
    assert any(e["event"] == "confidence_failed" for e in logs)


async def test_a_failing_exposure_step_never_changes_the_status(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    persister: FindingPersister,
) -> None:
    calls: list[str] = []
    pipe = Pipeline(
        app_config,
        uow_factory,
        investigation_service,
        persister,
        collectors(),
        exposure=Spy("exposure", calls, fail=True),
    )
    inv = await pipe.new_investigation()

    with capture_logs() as logs:
        status = await pipe.orchestrator.run(inv)

    assert status is InvestigationStatus.COMPLETED
    assert any(e["event"] == "exposure_failed" for e in logs)


async def test_every_calculation_adds_a_score_and_the_ui_reads_the_latest(
    pipeline: Pipeline, app_config: AppConfig
) -> None:
    inv = await pipeline.new_investigation()
    await pipeline.orchestrator.run(inv)
    again = ExposureService(
        pipeline.uow_factory,
        app_config.scoring,
        app_config.scoring_hash,
        lambda: FIXED_NOW + timedelta(hours=1),  # later than the pipeline's own run
        discoverable=pipeline.discoverable,
    )

    await again.run(inv)  # same stored findings, same scoring.yaml

    async with pipeline.uow_factory() as uow:
        scores = await uow.scores.list_by_investigation(inv)
        latest = await uow.scores.latest_exposure(inv)
    assert len(scores) == 2  # never overwritten
    assert latest is not None
    assert latest.id == scores[-1].id
    assert scores[0].exposure == pytest.approx(scores[1].exposure)  # reproducible
    assert scores[0].config_sha256 == scores[1].config_sha256 == app_config.scoring_hash


async def test_running_the_investigation_again_keeps_the_history(pipeline: Pipeline) -> None:
    inv = await pipeline.new_investigation()

    await pipeline.orchestrator.run(inv)
    await pipeline.orchestrator.run(inv)

    async with pipeline.uow_factory() as uow:
        scores = await uow.scores.list_by_investigation(inv)
    assert len(scores) == 2
    assert scores[0].exposure == pytest.approx(scores[1].exposure)  # same exposure, same score


async def test_n_runs_give_the_same_exposure(pipeline: Pipeline) -> None:
    """Re-scanning must not inflate the score: findings pile up per run, the exposure does not."""
    inv = await pipeline.new_investigation()

    totals: list[float] = []
    normalized: list[float | None] = []
    versions: set[str | None] = set()
    contributions: list[int] = []
    finding_counts: list[int] = []
    for _ in range(3):
        await pipeline.orchestrator.run(inv)
        async with pipeline.uow_factory() as uow:
            score = await uow.scores.latest_exposure(inv)
            finding_counts.append(len(await uow.findings.list_all(inv)))
        assert score is not None
        totals.append(score.total)
        normalized.append(score.normalized_total)
        versions.add(score.scale_version)
        contributions.append(len(score.contributions))

    assert finding_counts[0] < finding_counts[1] < finding_counts[2]  # the data does accumulate
    assert totals[1] == pytest.approx(totals[0])
    assert totals[2] == pytest.approx(totals[0])
    assert normalized[0] is not None
    assert normalized[1] == pytest.approx(normalized[0])
    assert normalized[2] == pytest.approx(normalized[0])
    assert len(versions) == 1  # same scale every time (ADR-029 (10))
    assert None not in versions
    assert contributions[0] == contributions[1] == contributions[2]


async def test_no_successful_collector_means_no_score(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    persister: FindingPersister,
) -> None:
    crashing = make_collector("crashy", Script(RuntimeError("boom")))
    pipe = Pipeline(app_config, uow_factory, investigation_service, persister, [crashing])
    inv = await pipe.new_investigation()

    status = await pipe.orchestrator.run(inv)

    assert status is InvestigationStatus.FAILED
    async with uow_factory() as uow:
        assert await uow.scores.latest(inv) is None


async def _record_runs(
    uow_factory: Callable[[], UnitOfWork],
    investigation_id: UUID,
    runs: list[tuple[str, CollectorRunStatus, timedelta]],
) -> None:
    """Store collector runs (name, status, age) for the only target of the investigation."""
    async with uow_factory() as uow:
        (target,) = await uow.targets.list_by_investigation(investigation_id)
        for name, status, age in runs:
            await uow.collector_runs.add(
                CollectorRun(
                    investigation_id=investigation_id,
                    target_id=target.id,
                    collector=name,
                    status=status,
                    attempts=1,
                    duration_seconds=0.1,
                    findings_count=0,
                    created_at=FIXED_NOW - age,
                )
            )
        await uow.commit()


async def _domain_case(service: InvestigationService) -> UUID:
    inv = await service.create("case", None)
    await service.add_target(inv.id, TargetCreate(type=TargetType.DOMAIN, value="example.com"))
    return inv.id


def _exposure(app_config: AppConfig, uow_factory: Callable[[], UnitOfWork]) -> ExposureService:
    return ExposureService(
        uow_factory,
        app_config.scoring,
        app_config.scoring_hash,
        lambda: FIXED_NOW,
        discoverable={
            "dns_like": frozenset({FindingType.SUBDOMAIN, FindingType.IP_ADDRESS}),
            "hibp_like": frozenset({FindingType.BREACH_EXPOSURE}),
            "seed_like": frozenset(),  # only echoes the input (like seed_pivot)
        },
    )


async def test_scoring_without_findings_gives_zero_over_what_was_measured(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    """A collector that succeeded and found nothing: a measured 0, with its coverage."""
    inv = await _domain_case(investigation_service)
    await _record_runs(uow_factory, inv, [("dns_like", CollectorRunStatus.SUCCESS, timedelta())])
    confidence = ConfidenceService(uow_factory, app_config.scoring, clock=lambda: FIXED_NOW)

    summary = await confidence.run(inv)
    score = await _exposure(app_config, uow_factory).run(inv)

    assert summary == ConfidenceSummary(0, 0, 0)
    assert score is not None
    assert score.total == 0
    assert score.normalized_total == 0
    assert score.attainable_max == pytest.approx(5 + 3)  # 10 subdomains x 0.5 + 3 IPs x 1
    assert score.contributions == []
    assert all(not c.capped for c in score.categories)


async def test_nothing_measured_means_no_score(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    """Only an echo collector succeeded (like seed_pivot) and SKIPPED does not count: there is
    nothing to normalize over, so no Score, no audit event, and the status is left alone."""
    inv = await _domain_case(investigation_service)
    await _record_runs(
        uow_factory,
        inv,
        [
            ("seed_like", CollectorRunStatus.SUCCESS, timedelta()),
            ("hibp_like", CollectorRunStatus.SKIPPED, timedelta()),
        ],
    )
    async with uow_factory() as uow:
        before = await uow.investigations.get(inv)

    with capture_logs() as logs:
        score = await _exposure(app_config, uow_factory).run(inv)

    assert score is None
    assert any(e["event"] == "exposure_not_attainable" for e in logs)
    async with uow_factory() as uow:
        assert await uow.scores.latest(inv) is None
        assert await uow.audit.latest_by_action(inv, EXPOSURE_RUN_ACTION) is None
        after = await uow.investigations.get(inv)
    assert before is not None
    assert after is not None
    assert after.status is before.status


async def test_an_old_success_keeps_a_collector_active_and_skipped_never_activates(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    inv = await _domain_case(investigation_service)
    await _record_runs(
        uow_factory,
        inv,
        [
            ("dns_like", CollectorRunStatus.SUCCESS, timedelta(days=30)),
            ("dns_like", CollectorRunStatus.ERROR, timedelta()),  # the latest run failed
            ("hibp_like", CollectorRunStatus.SKIPPED, timedelta()),
            ("hibp_like", CollectorRunStatus.TIMEOUT, timedelta(days=1)),
        ],
    )
    service = _exposure(app_config, uow_factory)

    async with uow_factory() as uow:
        caps = await service.capabilities(uow, inv)
        assert await uow.collector_runs.successful_collectors(inv) == {"dns_like"}
    score = await service.run(inv)

    assert set(caps.active) == {"dns_like"}
    assert caps.correlation_active is False
    assert score is not None
    by_name = {c.name: c for c in score.categories}
    assert by_name["credential"].coverage_status is CoverageStatus.NOT_EVALUATED
    assert by_name["credential"].normalized is None  # not evaluated is never 0
    # no correlation finished in this investigation: its category is not evaluated either
    assert by_name["correlation"].coverage_status is CoverageStatus.NOT_EVALUATED
    assert by_name["infrastructure"].coverage_status is CoverageStatus.PARTIAL


async def test_the_correlation_counts_once_it_has_finished(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    inv = await _domain_case(investigation_service)
    await _record_runs(uow_factory, inv, [("dns_like", CollectorRunStatus.SUCCESS, timedelta())])
    async with uow_factory() as uow:
        await uow.audit.add(
            AuditEvent(
                investigation_id=inv,
                action=CORRELATION_RUN_ACTION,
                entity_type="investigation",
                entity_id=inv,
                created_at=FIXED_NOW,
            )
        )
        await uow.commit()

    score = await _exposure(app_config, uow_factory).run(inv)

    assert score is not None
    correlation = next(c for c in score.categories if c.name == "correlation")
    assert correlation.coverage_status is CoverageStatus.COMPLETE
    assert correlation.normalized == 0


async def test_a_collector_no_longer_registered_only_warns(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    inv = await _domain_case(investigation_service)
    await _record_runs(
        uow_factory,
        inv,
        [
            ("dns_like", CollectorRunStatus.SUCCESS, timedelta()),
            ("uninstalled_plugin", CollectorRunStatus.SUCCESS, timedelta()),
        ],
    )

    with capture_logs() as logs:
        score = await _exposure(app_config, uow_factory).run(inv)

    assert score is not None
    warnings = [e for e in logs if e["event"] == "exposure_unregistered_collectors"]
    assert [w["collectors"] for w in warnings] == [["uninstalled_plugin"]]
    assert warnings[0]["log_level"] == "warning"
    assert score.scale_basis is not None
    assert set(score.scale_basis.active_collectors) == {"dns_like"}


async def test_confidence_and_exposure_share_one_reference_instant(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    persister: FindingPersister,
) -> None:
    calls: list[str] = []
    confidence, exposure = Spy("confidence", calls), Spy("exposure", calls)
    pipe = Pipeline(
        app_config,
        uow_factory,
        investigation_service,
        persister,
        collectors(),
        confidence=confidence,
        exposure=exposure,
    )
    inv = await pipe.new_investigation()

    await pipe.orchestrator.run(inv)
    instants = iter([FIXED_NOW + timedelta(minutes=m) for m in range(5)])
    analysis = AnalysisPipeline(
        Spy("correlation", calls),  # type: ignore[arg-type]
        confidence,  # type: ignore[arg-type]
        exposure,  # type: ignore[arg-type]
        clock=lambda: next(instants),
    )
    assert await analysis.run(inv) is True

    # the orchestrator's clock is FIXED_NOW; the pipeline read its clock ONCE for both steps
    assert confidence.reference_at == [FIXED_NOW, FIXED_NOW]
    assert exposure.reference_at == [FIXED_NOW, FIXED_NOW]


async def test_the_reference_instant_drives_freshness_and_is_stored(
    pipeline: Pipeline, app_config: AppConfig
) -> None:
    """With a reference a year later, freshness decays and the score keeps that instant."""
    inv = await pipeline.new_investigation()
    await pipeline.orchestrator.run(inv)
    later = FIXED_NOW + timedelta(days=365)
    confidence = ConfidenceService(
        pipeline.uow_factory, app_config.scoring, clock=lambda: FIXED_NOW
    )
    exposure = ExposureService(
        pipeline.uow_factory,
        app_config.scoring,
        app_config.scoring_hash,
        lambda: FIXED_NOW + timedelta(hours=1),  # computed after the pipeline's own score
        discoverable=pipeline.discoverable,
    )

    await confidence.run(inv, later)
    score = await exposure.run(inv, later)

    async with pipeline.uow_factory() as uow:
        scoring = await uow.findings.list_scoring(inv)
        stored = await uow.scores.latest_exposure(inv)
    assert all(s.breakdown and s.breakdown.factors["freshness"] < 1 for s in scoring.values())
    assert score is not None
    assert stored is not None
    assert stored.id == score.id
    assert stored.reference_at == later
    assert stored.computed_at == FIXED_NOW + timedelta(hours=1)  # not the reference instant
    snapshots = [c.snapshot for c in stored.contributions]
    assert all(s is not None and s.breakdown is not None for s in snapshots)


async def test_services_reject_unknown_and_closed_investigations(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
) -> None:
    confidence = ConfidenceService(uow_factory, app_config.scoring)
    exposure = ExposureService(
        uow_factory, app_config.scoring, app_config.scoring_hash, discoverable={"x": frozenset()}
    )
    inv = await investigation_service.create("to close", None)
    await investigation_service.close(inv.id)

    for service in (confidence, exposure):
        with pytest.raises(InvestigationNotFoundError):
            await service.run(UUID(int=1))
        with pytest.raises(InvestigationClosedError):
            await service.run(inv.id)
