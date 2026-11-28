"""Attainable maximum, coverage and normalization (ADR-029 (5)-(7), (13)).

The expected maxima are those of the REAL config/scoring.yaml and the built-in collectors: if a
weight or a collector changes, these numbers (and ADR-029 (13)) must be revisited on purpose.
"""

from __future__ import annotations

import random
from fractions import Fraction
from typing import Any
from uuid import uuid4

import pytest

from app.collectors.registry import CollectorRegistry, create_registry
from app.core.config import AppConfig, ExposureConfig, ScoringConfig
from app.core.settings import REPO_ROOT
from app.domain import FindingType, ProvenanceKind, TargetType
from app.domain.enums import CoverageStatus
from app.domain.score import ExposureScore
from app.scoring.attainable import Capabilities, attainable, rule_attainable
from app.scoring.exposure import ExposureCalculator
from tests.conftest import FIXED_NOW
from tests.unit.scoring.builders import golden_config, make_finding, make_relationship

FT = FindingType
HASH = "a" * 64


@pytest.fixture(scope="module")
def registry(app_config: AppConfig) -> CollectorRegistry:
    return create_registry(app_config.collectors, REPO_ROOT)


@pytest.fixture
def exposure_cfg(app_config: AppConfig) -> ExposureConfig:
    return app_config.scoring.exposure


def caps_of(
    registry: CollectorRegistry, names: list[str] | None = None, *, correlation: bool = True
) -> Capabilities:
    discoverable = registry.discoverable_types()
    chosen = discoverable if names is None else {n: discoverable[n] for n in names}
    return Capabilities(active=chosen, correlation_active=correlation)


def statuses(cfg: ExposureConfig, caps: Capabilities) -> dict[str, tuple[float, CoverageStatus]]:
    result = attainable(cfg, caps, set())
    # float only for readable comparisons: the exactness itself is tested below
    return {name: (float(c.attainable), c.status) for name, c in result.categories.items()}


def compute(
    cfg: ExposureConfig,
    caps: Capabilities,
    findings: list,  # type: ignore[type-arg]
    relationships: list | None = None,  # type: ignore[type-arg]
) -> ExposureScore | None:
    return ExposureCalculator(cfg).compute(
        uuid4(),
        findings,
        relationships or [],
        HASH,
        FIXED_NOW,
        capabilities=caps,
        reference_at=FIXED_NOW,
    )


# ------------------------------------------------------------------ the real configuration
def test_every_builtin_collector_and_the_correlation_reach_83(
    registry: CollectorRegistry, exposure_cfg: ExposureConfig
) -> None:
    result = attainable(exposure_cfg, caps_of(registry), set())

    assert result.total == 83
    assert result.coverage == Fraction(83, 100)
    assert statuses(exposure_cfg, caps_of(registry)) == {
        "identity": (18.0, CoverageStatus.PARTIAL),  # no collector discovers a person's name
        "contact": (0.0, CoverageStatus.NOT_EVALUATED),  # reserved rules (echo types only)
        "credential": (25.0, CoverageStatus.COMPLETE),
        "social": (15.0, CoverageStatus.COMPLETE),
        "infrastructure": (10.0, CoverageStatus.COMPLETE),
        "historical": (10.0, CoverageStatus.COMPLETE),
        "correlation": (5.0, CoverageStatus.COMPLETE),
    }
    assert result.extra_rules == ()


def test_without_hibp_credentials_are_not_evaluated_and_history_is_half(
    registry: CollectorRegistry, exposure_cfg: ExposureConfig
) -> None:
    names = [n for n in registry.names() if n != "hibp_breaches"]
    got = statuses(exposure_cfg, caps_of(registry, names))

    assert got["credential"] == (0.0, CoverageStatus.NOT_EVALUATED)
    assert got["historical"] == (5.0, CoverageStatus.PARTIAL)  # 5 of 10
    assert attainable(exposure_cfg, caps_of(registry, names), set()).total == 53


def test_a_domain_investigation_is_measured_over_32(
    registry: CollectorRegistry, exposure_cfg: ExposureConfig
) -> None:
    """The collectors of a domain target plus those of the IPs it pivots to."""
    names = [
        c.name
        for t in (TargetType.DOMAIN, TargetType.IP_ADDRESS)
        for c in registry.for_target_type(t)
    ]
    result = attainable(exposure_cfg, caps_of(registry, names), set())

    assert result.total == 32  # identity 12 + infrastructure 10 + historical 5 + correlation 5
    got = statuses(exposure_cfg, caps_of(registry, names))
    assert got["identity"] == (12.0, CoverageStatus.PARTIAL)
    assert got["infrastructure"] == (10.0, CoverageStatus.COMPLETE)
    assert got["historical"] == (5.0, CoverageStatus.PARTIAL)
    assert got["correlation"] == (5.0, CoverageStatus.COMPLETE)
    for name in ("contact", "credential", "social"):
        assert got[name] == (0.0, CoverageStatus.NOT_EVALUATED)


def test_the_collectors_filter_of_identity_organization(
    registry: CollectorRegistry, exposure_cfg: ExposureConfig
) -> None:
    rule = next(
        r for r in exposure_cfg.categories["identity"].rules if r.id == "identity.organization"
    )
    only_ip = caps_of(registry, ["rdap_ip"])  # emits organization, but is not in the filter
    with_domain = caps_of(registry, ["rdap_ip", "rdap_domain"])

    assert rule_attainable(rule, only_ip) is False
    assert rule_attainable(rule, with_domain) is True


def test_the_correlation_rule_needs_a_finished_correlation(
    registry: CollectorRegistry, exposure_cfg: ExposureConfig
) -> None:
    got = statuses(exposure_cfg, caps_of(registry, correlation=False))
    assert got["correlation"] == (0.0, CoverageStatus.NOT_EVALUATED)


# ----------------------------------------------------------------------------- union rule
def test_a_finding_that_scores_makes_its_rule_attainable(exposure_cfg: ExposureConfig) -> None:
    """No active collector discovers emails, yet one scored (e.g. an uninstalled plugin's)."""
    caps = Capabilities(active={"crtsh": frozenset({FT.SUBDOMAIN})}, correlation_active=False)
    inv = uuid4()
    email = make_finding(inv, FT.EMAIL, "a@example.com", confidence=1.0)

    score = compute(exposure_cfg, caps, [email])

    assert score is not None
    assert score.scale_basis is not None
    assert score.scale_basis.extra_attainable_rules == ["contact.email"]
    contact = next(c for c in score.categories if c.name == "contact")
    assert contact.attainable_max == 12  # 4 points x 3 occurrences
    assert contact.coverage_status is CoverageStatus.PARTIAL
    assert contact.normalized == pytest.approx(4 / 12)
    assert [r.rule_id for r in contact.rules if r.attainable] == ["contact.email"]


# ------------------------------------------------------------------------- normalization
def test_normalized_total_never_exceeds_100(
    registry: CollectorRegistry, exposure_cfg: ExposureConfig
) -> None:
    """Many deterministic random investigations, each with a random set of active collectors."""
    rng = random.Random(29)  # noqa: S311 - deterministic test data, not cryptography
    names = registry.names()
    scorable: list[tuple[FindingType, dict[str, Any]]] = [
        (FT.SUBDOMAIN, {}),
        (FT.IP_ADDRESS, {}),
        (FT.BREACH_EXPOSURE, {"older_than_5_years": True}),
        (FT.ACCOUNT_PRESENCE, {}),
        (FT.CERTIFICATE, {"expired": True}),
        (FT.DMARC_POLICY, {"policy": "none"}),
        (FT.EMAIL, {}),
        (FT.PHONE, {}),
        (FT.GRAVATAR_PROFILE, {}),
        (FT.DOMAIN_REGISTRATION, {"registrant_redacted": False}),
    ]
    for _ in range(300):
        inv = uuid4()
        chosen = rng.sample(names, rng.randint(1, len(names)))
        caps = caps_of(registry, chosen, correlation=rng.random() < 0.5)
        findings = [
            make_finding(
                inv,
                ftype,
                f"{ftype.value}-{i}",
                confidence=rng.uniform(0.2, 1.0),
                kind=rng.choice([ProvenanceKind.OBSERVED, ProvenanceKind.DERIVED]),
                metadata=metadata,
            )
            for i in range(rng.randint(0, 25))
            for ftype, metadata in [rng.choice(scorable)]
        ]
        relationships = [
            make_relationship(inv, [findings[0].id], confidence=rng.uniform(0.2, 1.0))
            for _ in range(rng.randint(0, 6))
            if findings
        ]

        score = compute(exposure_cfg, caps, findings, relationships)

        if score is None:
            assert not findings or attainable(exposure_cfg, caps, set()).total == 0
            continue
        assert score.normalized_total is not None
        assert 0 <= score.normalized_total <= 100
        for category in score.categories:
            assert category.attainable_max is not None
            assert category.score <= category.attainable_max + 1e-9
            if category.coverage_status is CoverageStatus.NOT_EVALUATED:
                assert category.normalized is None
            else:
                assert category.normalized is not None
                assert 0 <= category.normalized <= 1


def test_a_category_nothing_could_reach_is_none_never_zero(exposure_cfg: ExposureConfig) -> None:
    caps = Capabilities(active={"crtsh": frozenset({FT.SUBDOMAIN})}, correlation_active=False)
    score = compute(exposure_cfg, caps, [])

    assert score is not None
    assert score.normalized_total == 0  # measured and nothing found: a real 0 ...
    by_name = {c.name: c for c in score.categories}
    assert by_name["infrastructure"].normalized == 0  # ... where it could be measured
    assert by_name["infrastructure"].coverage_status is CoverageStatus.PARTIAL  # 5 of 10
    for name in ("identity", "contact", "credential", "social", "historical", "correlation"):
        assert by_name[name].coverage_status is CoverageStatus.NOT_EVALUATED
        assert by_name[name].normalized is None


def test_nothing_attainable_means_no_score(exposure_cfg: ExposureConfig) -> None:
    echo_only = Capabilities(active={"seed_pivot": frozenset()}, correlation_active=False)
    inv = uuid4()
    seed = make_finding(inv, FT.EMAIL, "me@example.com", seed=True)

    assert compute(exposure_cfg, echo_only, [seed]) is None
    assert compute(exposure_cfg, Capabilities(active={}, correlation_active=False), []) is None


def test_the_comparisons_are_exact_not_floating_point() -> None:
    """0.1 x 3 is 0.30000000000000004 in floats: with a 0.3 cap that would read as PARTIAL."""
    assert 0.1 * 3 != 0.3
    raw = golden_config().model_dump(mode="json")
    raw["exposure"]["categories"]["correlation"] = {
        "label": "Correlation",
        "description": "d",
        "max_points": 0.3,
        "rules": [
            {
                "id": "correlation.possible_same_entity",
                "kind": "relationship",
                "relationship_types": ["POSSIBLY_SAME_AS"],
                "points": 0.1,
                "max_occurrences": 3,
                "explanation": "x",
            }
        ],
    }
    raw["exposure"]["categories"]["identity"]["max_points"] = 24.7  # keep Σ max_points == 100
    cfg = ScoringConfig.model_validate(raw).exposure

    result = attainable(cfg, Capabilities(active={}, correlation_active=True), set())

    assert result.categories["correlation"].attainable == Fraction(3, 10)
    assert result.categories["correlation"].status is CoverageStatus.COMPLETE


def test_the_same_input_in_another_order_gives_the_same_scale_and_values(
    registry: CollectorRegistry, exposure_cfg: ExposureConfig
) -> None:
    inv = uuid4()
    findings = [
        make_finding(inv, FT.SUBDOMAIN, f"s{i}.example.com", confidence=0.5 + i / 40)
        for i in range(12)
    ] + [make_finding(inv, FT.BREACH_EXPOSURE, "Adobe", metadata={"older_than_5_years": True})]
    forward = caps_of(registry)
    backward = Capabilities(
        active=dict(reversed(list(forward.active.items()))), correlation_active=True
    )

    first = compute(exposure_cfg, forward, findings)
    second = compute(exposure_cfg, backward, list(reversed(findings)))

    assert first is not None
    assert second is not None
    assert first.model_dump(exclude={"id", "investigation_id"}) == second.model_dump(
        exclude={"id", "investigation_id"}
    )
    assert first.scale_version == second.scale_version
