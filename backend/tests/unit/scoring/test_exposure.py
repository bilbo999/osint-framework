"""ExposureCalculator: golden case calculated by hand, rules, saturation and explainability."""

from __future__ import annotations

import shutil
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import yaml

from app.core.config import ExposureConfig, ScoringConfig, load_config
from app.core.settings import REPO_ROOT
from app.domain import EntityType, Finding, FindingType, ProvenanceKind, RelationType
from app.domain.records import Relationship
from app.domain.score import CategoryScore, ExposureScore
from app.scoring.exposure import ExposureCalculator, json_equal
from tests.unit.scoring.builders import (
    golden_config,
    load_cases,
    make_finding,
    make_relationship,
    score_of,
)

FT = FindingType
HASH = "a" * 64


@pytest.fixture
def scoring() -> ScoringConfig:
    return golden_config()


@pytest.fixture
def cfg(scoring: ScoringConfig) -> ExposureConfig:
    return scoring.exposure


def compute(
    cfg: ExposureConfig,
    findings: list[Finding],
    relationships: list[Relationship] | None = None,
    inv: UUID | None = None,
) -> ExposureScore:
    return score_of(ExposureCalculator(cfg, 7), inv or uuid4(), findings, relationships or [])


def category(score: ExposureScore, name: str) -> CategoryScore:
    return next(c for c in score.categories if c.name == name)


# ----------------------------------------------------------------------------------- golden
def test_golden_mixed_investigation(cfg: ExposureConfig) -> None:
    case = load_cases("exposure_cases.yaml")["cases"][0]
    inv = uuid4()
    findings = [
        make_finding(
            inv,
            FindingType(spec["type"]),
            spec["value"],
            confidence=spec["confidence"],
            kind=ProvenanceKind(spec.get("kind", "OBSERVED")),
            metadata=spec.get("metadata"),
            seed=spec.get("seed", False),
        )
        for spec in case["findings"]
    ]
    findings += [
        make_finding(
            inv,
            FT.SUBDOMAIN,
            f"s{i}.example.com",
            confidence=case["subdomains"]["confidence"],
        )
        for i in range(case["subdomains"]["count"])
    ]

    score = compute(cfg, findings, inv=inv)

    expected = case["expected"]
    for name, values in expected.items():
        if name == "total":
            continue
        got = category(score, name)
        assert got.raw_points == pytest.approx(values["raw"]), name
        assert got.score == pytest.approx(values["score"]), name
        assert got.capped is values["capped"], name
    assert score.total == pytest.approx(expected["total"])
    assert score.total_max == 100


# ---------------------------------------------------------------------------- the rules
def test_category_saturates_at_max_points(cfg: ExposureConfig) -> None:
    inv = uuid4()
    breaches = [
        make_finding(inv, FT.BREACH_EXPOSURE, f"breach-{i}", confidence=1.0) for i in range(6)
    ]

    credential = category(compute(cfg, breaches, inv=inv), "credential")

    assert credential.capped is True
    assert credential.score == credential.max_points == 25
    assert credential.raw_points == 32  # only 4 occurrences count: 4 x 8
    assert len(credential.contributions) == 4


def test_max_occurrences_keeps_the_best_contributions(cfg: ExposureConfig) -> None:
    inv = uuid4()
    emails = [
        make_finding(inv, FT.EMAIL, f"{c}@example.com", confidence=conf)
        for c, conf in (("a", 0.5), ("b", 0.9), ("c", 0.3), ("d", 0.8), ("e", 0.7))
    ]
    by_id = {f.id: f for f in emails}

    contact = category(compute(cfg, emails, inv=inv), "contact")

    kept = sorted(
        by_id[c.finding_id].normalized_value for c in contact.contributions if c.finding_id
    )
    assert kept == ["b@example.com", "d@example.com", "e@example.com"]  # .9 .8 .7


def test_min_confidence_excludes_weak_findings(cfg: ExposureConfig) -> None:
    inv = uuid4()
    weak = make_finding(inv, FT.EMAIL, "a@example.com", confidence=0.19)
    edge = make_finding(inv, FT.EMAIL, "b@example.com", confidence=0.20)

    contact = category(compute(cfg, [weak, edge], inv=inv), "contact")

    assert [c.finding_id for c in contact.contributions] == [edge.id]  # exactly at the threshold


def test_metadata_equals_filters_dmarc_policy(cfg: ExposureConfig) -> None:
    inv = uuid4()
    none_policy = make_finding(
        inv, FT.DMARC_POLICY, "v=DMARC1; p=none", metadata={"policy": "none"}
    )
    reject = make_finding(inv, FT.DMARC_POLICY, "v=DMARC1; p=reject", metadata={"policy": "reject"})
    absent = make_finding(inv, FT.DMARC_POLICY, "absent")

    contribs = category(compute(cfg, [reject, absent, none_policy], inv=inv), "infrastructure")

    assert [c.finding_id for c in contribs.contributions] == [none_policy.id]
    assert contribs.contributions[0].rule_id == "infrastructure.no_dmarc"


def test_json_equal_is_strict_about_booleans() -> None:
    assert json_equal(True, True)
    assert not json_equal(1, True)
    assert not json_equal(True, 1)
    assert not json_equal(None, False)
    assert json_equal(1, 1.0)
    assert json_equal({"a": [1, True]}, {"a": [1, True]})
    assert not json_equal({"a": 1}, {"a": 1, "b": 2})


def test_missing_metadata_key_never_matches(cfg: ExposureConfig) -> None:
    inv = uuid4()
    old = make_finding(inv, FT.BREACH_EXPOSURE, "b1", metadata={"older_than_5_years": "true"})

    historical = category(compute(cfg, [old], inv=inv), "historical")

    assert historical.contributions == []  # the string "true" is not the boolean true


def test_provenance_multiplier_scales_the_points(cfg: ExposureConfig) -> None:
    inv = uuid4()
    findings = [
        make_finding(inv, FT.PHONE, "+1 555 0100", confidence=0.5, kind=ProvenanceKind.DERIVED),
    ]

    contribution = category(compute(cfg, findings, inv=inv), "contact").contributions[0]

    assert contribution.points == pytest.approx(6 * 0.5 * 0.9)


def test_user_seed_findings_never_score(cfg: ExposureConfig) -> None:
    inv = uuid4()
    seeds = [
        make_finding(inv, FT.EMAIL, "me@example.com", confidence=1.0, seed=True),
        make_finding(inv, FT.PERSON_NAME, "Jane Roe", confidence=1.0, seed=True),
    ]

    score = compute(cfg, seeds, inv=inv)

    assert score.total == 0
    assert score.contributions == []


def test_relationship_rules_use_possibly_same_as(cfg: ExposureConfig) -> None:
    inv = uuid4()
    a = make_finding(inv, FT.EMAIL, "jroe@example.com")
    b = make_finding(inv, FT.USERNAME, "jroe")
    linked = make_relationship(inv, [a.id, b.id], confidence=0.5)
    stated = make_relationship(inv, [a.id], rel_type=RelationType.RESOLVES_TO)
    weak = make_relationship(inv, [a.id], confidence=0.1)

    correlation = category(compute(cfg, [a, b], [linked, stated, weak], inv=inv), "correlation")

    assert [c.relationship_id for c in correlation.contributions] == [linked.id]
    assert correlation.contributions[0].finding_id is None
    assert correlation.score == pytest.approx(1 * 0.5 * 0.6)  # points x confidence x CORRELATED


def test_relationship_resting_only_on_user_seeds_does_not_score(cfg: ExposureConfig) -> None:
    inv = uuid4()
    s1 = make_finding(inv, FT.EMAIL, "me@example.com", seed=True)
    s2 = make_finding(inv, FT.USERNAME, "me", seed=True)
    only_seeds = make_relationship(inv, [s1.id, s2.id])
    real = make_finding(inv, FT.USERNAME, "me2")
    mixed = make_relationship(inv, [s1.id, real.id])

    score = compute(cfg, [s1, s2, real], [only_seeds, mixed], inv=inv)

    assert [c.relationship_id for c in category(score, "correlation").contributions] == [mixed.id]


def test_synthetic_input_makes_a_synthetic_score(cfg: ExposureConfig) -> None:
    inv = uuid4()
    real = make_finding(inv, FT.EMAIL, "a@example.com")
    demo = make_finding(inv, FT.EMAIL, "b@example.com", synthetic=True)

    assert compute(cfg, [real], inv=inv).is_synthetic is False
    assert compute(cfg, [real, demo], inv=inv).is_synthetic is True


# --------------------------------------------------------------------------- explainability
def test_explainability_invariants(cfg: ExposureConfig) -> None:
    inv = uuid4()
    findings = [
        make_finding(inv, FT.BREACH_EXPOSURE, f"b{i}", metadata={"older_than_5_years": i % 2 == 0})
        for i in range(6)
    ] + [make_finding(inv, FT.EMAIL, f"{i}@example.com", confidence=0.4 + i / 10) for i in range(5)]

    score = compute(cfg, findings, inv=inv)

    for cat in score.categories:
        assert sum(c.points for c in cat.contributions) == pytest.approx(cat.raw_points)
        assert cat.score == pytest.approx(min(cat.max_points, cat.raw_points))
        assert cat.capped == (cat.raw_points >= cat.max_points)
        assert all(c.category == cat.name for c in cat.contributions)
        assert all(c.rule_id.startswith(f"{cat.name}.") for c in cat.contributions)
    assert score.total == pytest.approx(sum(c.score for c in score.categories))
    assert 0 <= score.total <= score.total_max
    assert sum(c.max_points for c in score.categories) == score.total_max
    assert len(score.categories) == 7


def test_every_contribution_names_its_finding_and_explains_itself(cfg: ExposureConfig) -> None:
    inv = uuid4()
    f = make_finding(inv, FT.EMAIL, "jroe@example.com", confidence=0.8)

    contribution = category(compute(cfg, [f], inv=inv), "contact").contributions[0]

    assert contribution.finding_id == f.id
    assert "Emails are public." in contribution.explanation  # the rule's own explanation
    assert "email: jroe@example.com" in contribution.explanation  # the finding's value
    assert "OBSERVED" in contribution.explanation


def test_double_counting_across_categories_is_intentional(cfg: ExposureConfig) -> None:
    inv = uuid4()
    old = make_finding(inv, FT.BREACH_EXPOSURE, "b1", metadata={"older_than_5_years": True})

    score = compute(cfg, [old], inv=inv)

    assert category(score, "credential").contributions[0].finding_id == old.id
    assert category(score, "historical").contributions[0].finding_id == old.id


def test_exposure_confidence_is_the_evidence_base_not_the_score(cfg: ExposureConfig) -> None:
    inv = uuid4()
    a = make_finding(inv, FT.EMAIL, "a@example.com", confidence=0.9)
    b = make_finding(inv, FT.EMAIL, "b@example.com", confidence=0.5)

    score = compute(cfg, [a, b], inv=inv)

    assert score.confidence == pytest.approx(0.7)
    assert compute(cfg, [], inv=inv).confidence == 0.0


# ----------------------------------------------------------------------- reproducibility
def test_same_input_same_output_regardless_of_order(cfg: ExposureConfig) -> None:
    inv = uuid4()
    findings = [
        make_finding(inv, FT.EMAIL, f"{i}@example.com", confidence=0.5 + (i % 3) / 10)
        for i in range(8)  # ties on purpose
    ]
    shuffled = sorted(findings, key=lambda f: str(f.id))  # another order, same set

    first = compute(cfg, findings, inv=inv)
    second = compute(cfg, shuffled, inv=inv)

    assert first.model_dump(exclude={"id"}) == second.model_dump(exclude={"id"})
    assert first.scoring_hash == second.scoring_hash == HASH
    assert first.scoring_version == 7


def test_editing_a_weight_in_a_copy_of_the_yaml_changes_the_total(tmp_path: Path) -> None:
    """No code involved: a different scoring.yaml gives a different score and another hash."""
    config_dir = tmp_path / "config"
    shutil.copytree(REPO_ROOT / "config", config_dir)
    inv = uuid4()
    findings = [make_finding(inv, FT.EMAIL, "a@example.com", confidence=1.0)]

    def total(directory: Path) -> tuple[float, str]:
        app = load_config(directory)
        score = score_of(
            ExposureCalculator(app.scoring.exposure, app.scoring.version),
            inv,
            findings,
            scoring_hash=app.scoring_hash,
        )
        return score.total, app.scoring_hash

    before, hash_before = total(config_dir)
    path = config_dir / "scoring.yaml"
    path.write_text(
        path.read_text("utf-8").replace(
            "finding_types: [email], points: 4", "finding_types: [email], points: 5"
        ),
        "utf-8",
    )
    after, hash_after = total(config_dir)

    assert before == pytest.approx(4.0)
    assert after == pytest.approx(5.0)
    assert hash_before != hash_after
    assert yaml.safe_load(path.read_text("utf-8"))["version"] >= 1


def test_the_real_config_scores_the_documented_example(app_config) -> None:  # type: ignore[no-untyped-def]
    inv = uuid4()
    findings = [make_finding(inv, FT.EMAIL, "a@example.com", confidence=1.0)]
    score = score_of(
        ExposureCalculator(app_config.scoring.exposure, app_config.scoring.version), inv, findings
    )
    assert score.total == pytest.approx(4.0)  # contact.email: 4 points x 1.0 x 1.0


def test_the_real_config_documents_the_intentional_double_counting(app_config) -> None:  # type: ignore[no-untyped-def]
    rules = {r.id: r for c in app_config.scoring.exposure.categories.values() for r in c.rules}
    assert "intentional" in rules["credential.breach"].explanation
    assert "intentional" in rules["historical.old_breach"].explanation


# ------------------------------------------------------------------------ same exposure (ADR-024)
def test_the_same_exposure_reported_many_times_counts_once(cfg: ExposureConfig) -> None:
    inv, target = uuid4(), uuid4()
    repeated = [  # two collectors, three runs: nine findings, one breach on one account
        make_finding(inv, FT.BREACH_EXPOSURE, "Adobe", confidence=0.9, source=source).model_copy(
            update={"target_id": target}
        )
        for source in ("hibp", "dns", "rdap")
        for _ in range(3)
    ]

    credential = category(compute(cfg, repeated, inv=inv), "credential")

    assert len(credential.contributions) == 1
    assert credential.raw_points == pytest.approx(8 * 0.9)


def test_the_best_report_of_an_exposure_is_the_one_that_counts(cfg: ExposureConfig) -> None:
    inv, target = uuid4(), uuid4()
    weak = make_finding(inv, FT.BREACH_EXPOSURE, "Adobe", confidence=0.4)
    strong = make_finding(inv, FT.BREACH_EXPOSURE, "Adobe", confidence=0.9)
    findings = [
        weak.model_copy(update={"target_id": target}),
        strong.model_copy(update={"target_id": target}),
    ]

    for ordered in (findings, findings[::-1]):
        credential = category(compute(cfg, ordered, inv=inv), "credential")
        assert [c.finding_id for c in credential.contributions] == [strong.id]


def test_the_same_breach_on_two_accounts_counts_twice(cfg: ExposureConfig) -> None:
    inv = uuid4()
    findings = [
        make_finding(inv, FT.BREACH_EXPOSURE, "Adobe").model_copy(update={"target_id": uuid4()})
        for _ in range(2)
    ]

    credential = category(compute(cfg, findings, inv=inv), "credential")

    assert len(credential.contributions) == 2


def test_a_fact_the_source_attaches_to_a_subject_is_the_same_whoever_asked(
    cfg: ExposureConfig,
) -> None:
    inv = uuid4()
    hint = (EntityType.DOMAIN, "example.com", RelationType.HAS_SUBDOMAIN)
    findings = [
        make_finding(inv, FT.SUBDOMAIN, "www.example.com").model_copy(
            update={"target_id": uuid4(), "relation_hint": _hint(hint)}
        )
        for _ in range(2)
    ]
    other = make_finding(inv, FT.SUBDOMAIN, "api.example.com").model_copy(
        update={"relation_hint": _hint(hint)}
    )

    infra = category(compute(cfg, [*findings, other], inv=inv), "infrastructure")

    assert len(infra.contributions) == 2  # www once, api once


def _hint(spec: tuple[EntityType, str, RelationType]):  # type: ignore[no-untyped-def]
    from app.domain import RelationHint

    return RelationHint(subject_type=spec[0], subject_value=spec[1], relation=spec[2])


def test_the_total_does_not_change_when_every_finding_is_repeated(cfg: ExposureConfig) -> None:
    inv, target = uuid4(), uuid4()
    once = [
        make_finding(inv, FT.BREACH_EXPOSURE, "Adobe").model_copy(update={"target_id": target}),
        make_finding(inv, FT.ACCOUNT_PRESENCE, "github:jroe").model_copy(
            update={"target_id": target}
        ),
        make_finding(inv, FT.TECHNOLOGY, "nginx").model_copy(update={"target_id": target}),
    ]
    again = [f.model_copy(update={"id": uuid4()}) for f in once]

    assert compute(cfg, once + again * 2, inv=inv).total == pytest.approx(
        compute(cfg, once, inv=inv).total
    )


# --------------------------------------------------------------------------------- rule filters
def _with_collector_filter(scoring: ScoringConfig) -> ExposureConfig:
    raw = scoring.model_dump(mode="json")
    for rule in raw["exposure"]["categories"]["social"]["rules"]:
        if rule["id"] == "social.account":
            rule["collectors"] = ["username_github"]
            rule["metadata_equals"] = {"role": "owner"}
    return ScoringConfig.model_validate(raw).exposure


def test_a_rule_can_be_limited_to_the_collector_that_describes_the_target(
    scoring: ScoringConfig,
) -> None:
    cfg = _with_collector_filter(scoring)
    inv = uuid4()
    own = make_finding(inv, FT.ACCOUNT_PRESENCE, "github:a", metadata={"role": "owner"})
    other_collector = make_finding(inv, FT.ACCOUNT_PRESENCE, "gitlab:b", metadata={"role": "owner"})
    other_role = make_finding(inv, FT.ACCOUNT_PRESENCE, "github:c", metadata={"role": "other"})
    own = own.model_copy(update={"collector": "username_github"})
    other_collector = other_collector.model_copy(update={"collector": "username_gitlab"})
    other_role = other_role.model_copy(update={"collector": "username_github"})

    social = category(compute(cfg, [own, other_collector, other_role], inv=inv), "social")

    assert [c.finding_id for c in social.contributions] == [own.id]  # both filters apply


def test_the_real_config_only_scores_the_domain_registrant_as_organization(app_config) -> None:  # type: ignore[no-untyped-def]
    inv = uuid4()
    registrant = make_finding(
        inv, FT.ORGANIZATION, "Example Org", metadata={"role": "registrant"}, confidence=1.0
    ).model_copy(update={"collector": "rdap_domain"})
    network_owner = make_finding(
        inv, FT.ORGANIZATION, "Hosting Co", metadata={"roles": ["registrant"]}, confidence=1.0
    ).model_copy(update={"collector": "rdap_ip"})

    calc = ExposureCalculator(app_config.scoring.exposure, app_config.scoring.version)
    both = score_of(calc, inv, [registrant, network_owner])
    only_network = score_of(calc, inv, [network_owner])

    assert both.total == pytest.approx(4.0)
    assert only_network.total == 0.0


# --------------------------------------------------------------- inference and synthetic labels
def test_contributions_say_what_they_rest_on(cfg: ExposureConfig) -> None:
    inv = uuid4()
    observed = make_finding(inv, FT.ACCOUNT_PRESENCE, "github:jroe")
    rel = make_relationship(inv, [observed.id], confidence=0.8)

    score = compute(cfg, [observed], [rel], inv=inv)

    by_rule = {c.rule_id: c for c in score.contributions}
    assert by_rule["social.account"].provenance_kind is ProvenanceKind.OBSERVED
    assert by_rule["social.account"].is_inference is False
    assert by_rule["correlation.possible_same_entity"].provenance_kind is ProvenanceKind.CORRELATED
    assert by_rule["correlation.possible_same_entity"].is_inference is True


def test_a_category_is_synthetic_only_when_its_own_data_is(cfg: ExposureConfig) -> None:
    inv = uuid4()
    findings = [
        make_finding(inv, FT.ACCOUNT_PRESENCE, "github:jroe", synthetic=True),
        make_finding(inv, FT.SUBDOMAIN, "www.example.com"),
    ]

    score = compute(cfg, findings, inv=inv)

    assert category(score, "social").is_synthetic is True
    assert category(score, "infrastructure").is_synthetic is False
    assert score.is_synthetic is True


def test_the_real_config_does_not_discount_by_provenance(app_config) -> None:  # type: ignore[no-untyped-def]
    """ADR-029 (2): the multipliers are 1.0; an inference is still capped by its confidence
    (provenance_caps) and labelled as an inference, but its points are not cut a second time."""
    exposure = app_config.scoring.exposure
    assert set(exposure.provenance_multipliers.values()) == {1.0}
    inv = uuid4()
    a = make_finding(inv, FT.EMAIL, "jroe@example.com")
    rel = make_relationship(inv, [a.id], confidence=0.5)

    score = score_of(ExposureCalculator(exposure, app_config.scoring.version), inv, [a], [rel])

    (linked,) = category(score, "correlation").contributions
    assert linked.points == pytest.approx(1 * 0.5)  # points x confidence x 1.0
    assert linked.is_inference is True
    assert linked.snapshot is not None
    assert linked.snapshot.multiplier == 1.0
