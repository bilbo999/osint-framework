"""Pipeline with the REAL built-in collectors on SQLite: orchestrator -> pivots -> correlation ->
confidence -> exposure. Only the outside world is faked (DNS zone and respx for RDAP).

The scripted collectors of `test_scoring_pipeline.py` cannot catch what the real ones emit: the
domain of a gmail address, the owner of the network behind an IP, the number the user typed.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
import pytest
import respx

from app.collectors.base import Collector, CollectorDependencies
from app.collectors.builtin import rdap_ip
from app.collectors.builtin.dns_records import DnsRecordsCollector
from app.collectors.builtin.email_basics import EmailBasicsCollector
from app.collectors.builtin.phone_basics import PhoneBasicsCollector
from app.collectors.builtin.rdap_ip import RdapIpCollector
from app.collectors.registry import CollectorRegistry
from app.collectors.resilience import (
    CircuitBreakerRegistry,
    DefaultResilientExecutor,
    InMemoryRateLimiter,
)
from app.core.config import AppConfig
from app.db.uow import UnitOfWork
from app.domain import Finding, FindingType, InvestigationStatus, TargetType
from app.domain.enums import CoverageStatus
from app.domain.score import ExposureScore
from app.schemas.investigation import TargetCreate
from app.scoring.confidence import ConfidenceService
from app.scoring.exposure import ExposureService
from app.services.correlation import CorrelationService
from app.services.investigations import InvestigationService
from app.services.orchestrator import InvestigationOrchestrator
from app.services.persistence import FindingPersister
from tests.conftest import FIXED_NOW, FIXTURES_DIR
from tests.fixtures.fake_dns import FakeResolver
from tests.fixtures.fakes import FakeClock, execution_config

BOOTSTRAP_V4 = "https://data.iana.org/rdap/ipv4.json"
IP_URL = "https://rdap.example.org/ip/ip/192.0.2.1"
ZONE: dict[tuple[str, str], list[str] | Exception] = {
    ("example.com", "A"): ["192.0.2.1"],
    ("example.com", "MX"): ["10 mail.example.com."],
    ("gmail.com", "MX"): ["5 gmail-smtp-in.l.google.com."],
    ("gmail.com", "A"): ["192.0.2.99"],  # would be scanned if gmail.com became a target
}


def load(name: str) -> Any:
    return json.loads((FIXTURES_DIR / "responses" / name).read_text(encoding="utf-8"))


@dataclass
class Real:
    uow_factory: Callable[[], UnitOfWork]
    service: InvestigationService
    orchestrator: InvestigationOrchestrator
    resolver: FakeResolver

    async def investigate(self, target_type: TargetType, value: str) -> UUID:
        inv = await self.service.create("case", None)
        await self.service.add_target(inv.id, TargetCreate(type=target_type, value=value))
        return inv.id

    async def targets(self, inv: UUID) -> dict[str, UUID | None]:
        async with self.uow_factory() as uow:
            found = await uow.targets.list_by_investigation(inv)
        return {t.value: t.parent_target_id for t in found}

    async def score(self, inv: UUID) -> ExposureScore:
        async with self.uow_factory() as uow:
            score = await uow.scores.latest_exposure(inv)
        assert score is not None
        return score

    async def findings(self, inv: UUID) -> list[Finding]:
        async with self.uow_factory() as uow:
            return await uow.findings.list_all(inv)


@pytest.fixture
async def real(
    app_config: AppConfig,
    uow_factory: Callable[[], UnitOfWork],
    investigation_service: InvestigationService,
    persister: FindingPersister,
) -> AsyncIterator[Real]:
    rdap_ip.clear_bootstrap_cache()
    resolver = FakeResolver(ZONE)
    registry = CollectorRegistry()
    for cls in (EmailBasicsCollector, DnsRecordsCollector, RdapIpCollector, PhoneBasicsCollector):
        registry.register(cls)
    config = execution_config(app_config)
    async with httpx.AsyncClient() as client:

        def deps(cls: type[Collector]) -> CollectorDependencies:
            return CollectorDependencies(
                clock=lambda: FIXED_NOW, dns_resolver=resolver, http_client=client
            )

        orchestrator = InvestigationOrchestrator(
            registry=registry,
            executor=DefaultResilientExecutor(
                InMemoryRateLimiter(), CircuitBreakerRegistry(), sleep=FakeClock().sleep
            ),
            persister=persister,
            uow_factory=uow_factory,
            deps_factory=deps,
            config=config,
            clock=lambda: FIXED_NOW,
            correlation=CorrelationService(
                uow_factory, app_config.settings.entity_resolution, clock=lambda: FIXED_NOW
            ),
            confidence=ConfidenceService(uow_factory, app_config.scoring, clock=lambda: FIXED_NOW),
            exposure=ExposureService(
                uow_factory,
                app_config.scoring,
                app_config.scoring_hash,
                lambda: FIXED_NOW,
                discoverable=registry.discoverable_types(),
            ),
        )
        yield Real(uow_factory, investigation_service, orchestrator, resolver)


def mock_rdap() -> None:
    respx.get(BOOTSTRAP_V4).mock(
        return_value=httpx.Response(200, json=load("rdap_bootstrap_ipv4.json"))
    )
    respx.get(IP_URL).mock(return_value=httpx.Response(200, json=load("rdap_ip_192_0_2_1.json")))


# ------------------------------------------------------------------------------ A1: pivots
async def test_a_gmail_address_never_makes_gmail_a_target(real: Real) -> None:
    inv = await real.investigate(TargetType.EMAIL, "persona@gmail.com")

    status = await real.orchestrator.run(inv)

    assert status is InvestigationStatus.COMPLETED
    assert set(await real.targets(inv)) == {"persona@gmail.com"}  # no child "gmail.com"
    assert ("gmail.com", "A") not in real.resolver.queries  # the provider was never scanned
    findings = await real.findings(inv)
    assert FindingType.DOMAIN in {f.type for f in findings}  # the domain IS reported...
    assert not any(f.type is FindingType.IP_ADDRESS for f in findings)  # ...but not pivoted on


async def test_the_domain_of_a_company_address_is_still_a_pivot(real: Real) -> None:
    inv = await real.investigate(TargetType.EMAIL, "jane@example.com")

    await real.orchestrator.run(inv)

    targets = await real.targets(inv)
    assert set(targets) >= {"jane@example.com", "example.com"}
    assert targets["example.com"] is not None  # a child of the email target
    assert ("example.com", "A") in real.resolver.queries


# ----------------------------------------------------- A2: who the exposure is about
@respx.mock
async def test_the_owner_of_the_hosting_network_is_not_the_identity_of_the_target(
    real: Real,
) -> None:
    mock_rdap()
    inv = await real.investigate(TargetType.DOMAIN, "example.com")

    status = await real.orchestrator.run(inv)

    assert status is InvestigationStatus.COMPLETED
    findings = await real.findings(inv)
    orgs = [f for f in findings if f.type is FindingType.ORGANIZATION]
    assert [(o.value, o.collector) for o in orgs] == [("Example Hosting Ltd", "rdap_ip")]
    score = await real.score(inv)
    by_category = {c.name: c for c in score.categories}
    assert by_category["identity"].score == 0.0  # the hosting provider is not "who they are"
    assert "identity.organization" not in {c.rule_id for c in score.contributions}
    assert "infrastructure.ip_address" in {c.rule_id for c in score.contributions}


@respx.mock
async def test_rescanning_with_real_collectors_does_not_change_the_score(real: Real) -> None:
    mock_rdap()
    inv = await real.investigate(TargetType.DOMAIN, "example.com")

    totals: list[float] = []
    normalized: list[float | None] = []
    versions: set[str | None] = set()
    counts: list[int] = []
    for _ in range(3):
        await real.orchestrator.run(inv)
        score = await real.score(inv)
        totals.append(score.total)
        normalized.append(score.normalized_total)
        versions.add(score.scale_version)
        counts.append(len(score.contributions))
        # with real collectors validate_output keeps every finding within its declared types,
        # so the union rule never kicks in (if it did, a collector would be missing from the
        # registry: ADR-029 (5))
        assert score.scale_basis is not None
        assert score.scale_basis.extra_attainable_rules == []

    assert totals[0] > 0
    assert totals[1] == pytest.approx(totals[0])
    assert totals[2] == pytest.approx(totals[0])
    assert normalized[0] is not None
    assert normalized[1] == pytest.approx(normalized[0])
    assert normalized[2] == pytest.approx(normalized[0])
    assert len(versions) == 1
    assert counts[0] == counts[1] == counts[2]


async def test_a_phone_number_the_user_typed_is_not_discovered_exposure(real: Real) -> None:
    inv = await real.investigate(TargetType.PHONE, "+1 555 0100 123")

    status = await real.orchestrator.run(inv)

    assert status is InvestigationStatus.COMPLETED
    findings = await real.findings(inv)
    phones = [f for f in findings if f.type is FindingType.PHONE]
    assert phones
    assert all(f.is_user_seed for f in phones)
    score = await real.score(inv)
    contact = next(c for c in score.categories if c.name == "contact")
    assert contact.score == 0.0
    assert score.total == 0.0
    # ADR-029: an echo cannot measure the contact category: it is not evaluated, not a 0
    assert contact.coverage_status is CoverageStatus.NOT_EVALUATED
    assert contact.normalized is None
