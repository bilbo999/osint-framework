from __future__ import annotations

from uuid import UUID, uuid4

import pytest

from app.analyzers.entity_resolution import IMPLIED_BY_KEY, EntityResolver
from app.core.config import AppConfig, EntityResolutionSection
from app.domain import EntityType, FindingType, ProvenanceKind, RelationType, Target, TargetType
from app.domain.entity import Entity
from tests.unit.analyzers.builders import finding

FT = FindingType


@pytest.fixture
def cfg(app_config: AppConfig) -> EntityResolutionSection:
    return app_config.settings.entity_resolution


@pytest.fixture
def resolver(cfg: EntityResolutionSection) -> EntityResolver:
    return EntityResolver(cfg)


def only(entities: list[Entity], entity_type: EntityType) -> list[Entity]:
    return [e for e in entities if e.type is entity_type]


def test_no_findings_no_entities(resolver: EntityResolver) -> None:
    result = resolver.resolve([])
    assert result.entities == []
    assert result.candidates == []


def test_exact_duplicates_from_different_sources_merge_into_one_entity(
    resolver: EntityResolver,
) -> None:
    inv = uuid4()
    a = finding(inv, FT.DOMAIN, "example.com", source="dns")
    b = finding(inv, FT.DOMAIN, "example.com", source="crtsh")
    result = resolver.resolve([a, b])
    [entity] = result.entities
    assert entity.type is EntityType.DOMAIN
    assert set(entity.finding_ids) == {a.id, b.id}
    assert entity.sources == {"dns", "crtsh"}
    assert result.finding_entity == {a.id: entity.id, b.id: entity.id}


def test_domain_and_ns_record_with_the_same_value_are_one_entity(
    resolver: EntityResolver,
) -> None:
    inv = uuid4()
    result = resolver.resolve(
        [
            finding(inv, FT.DOMAIN, "example.com"),
            finding(inv, FT.NS_RECORD, "example.com", source="rdap"),
            finding(inv, FT.SUBDOMAIN, "mail.example.com"),
        ]
    )
    assert sorted(e.type.value for e in result.entities) == ["domain", "subdomain"]


def test_never_merge_types_stay_one_entity_per_source(resolver: EntityResolver) -> None:
    inv = uuid4()
    seed = finding(inv, FT.PERSON_NAME, "John Smith", source="user_seed")
    rdap = finding(inv, FT.PERSON_NAME, "John Smith", source="rdap")
    again = finding(inv, FT.PERSON_NAME, "John Smith", source="rdap")
    result = resolver.resolve([seed, rdap, again])
    people = only(result.entities, EntityType.PERSON)
    assert len(people) == 2  # not merged across sources...
    by_source = {next(iter(p.sources)): p for p in people}
    assert set(by_source["rdap"].finding_ids) == {rdap.id, again.id}  # ...but dedup within one
    # They are the same string, so they are strong candidates, never one entity.
    assert [round(c.features["string_similarity"], 2) for c in result.candidates] == [1.0]


def test_entity_ids_are_deterministic_and_order_independent(resolver: EntityResolver) -> None:
    inv = uuid4()
    findings = [
        finding(inv, FT.DOMAIN, "example.com"),
        finding(inv, FT.EMAIL, "john@example.com", source="gravatar"),
        finding(inv, FT.USERNAME, "john", source="github"),
    ]
    first = resolver.resolve(findings)
    second = resolver.resolve(list(reversed(findings)))
    assert [e.id for e in first.entities] == [e.id for e in second.entities]
    assert [c.model_dump() for c in first.candidates] == [c.model_dump() for c in second.candidates]


def test_attribute_findings_hang_from_their_subject_never_loose(
    resolver: EntityResolver,
) -> None:
    inv = uuid4()
    domain = finding(inv, FT.DOMAIN, "example.com")
    spf = finding(
        inv,
        FT.SPF_POLICY,
        "v=spf1 -all",
        hint=(EntityType.DOMAIN, "example.com", RelationType.ASSOCIATED_WITH),
    )
    reg = finding(inv, FT.DOMAIN_REGISTRATION, "example.com", source="rdap")
    result = resolver.resolve([domain, spf, reg])
    [entity] = result.entities
    assert entity.attributes == {"spf_policy": [spf.id], "domain_registration": [reg.id]}
    assert entity.finding_ids == [domain.id]
    assert result.finding_subject[spf.id] == entity.id
    assert spf.id not in result.finding_entity


def test_attribute_without_hint_uses_derived_from_then_target(resolver: EntityResolver) -> None:
    inv = uuid4()
    target = Target(investigation_id=inv, type=TargetType.EMAIL, value="Ann@Example.com")
    email = finding(inv, FT.EMAIL, "ann@example.com", source="seed", target_id=target.id)
    via_parent = finding(
        inv,
        FT.EMAIL_VALIDATION,
        "valid",
        source="email_basics",
        derived_from=[email.id],
        kind=ProvenanceKind.DERIVED,
    )
    via_target = finding(inv, FT.GRAVATAR_PROFILE, "abc123", source="gravatar", target_id=target.id)
    orphan = finding(inv, FT.TECHNOLOGY, "nginx", source="http")
    result = resolver.resolve([email, via_parent, via_target, orphan], {target.id: target})
    [entity] = result.entities
    assert entity.attributes["email_validation"] == [via_parent.id]
    assert entity.attributes["gravatar_profile"] == [via_target.id]
    assert orphan.id not in result.finding_subject  # no subject, no attachment, no invention


def test_relation_hint_subject_is_found_or_implied_with_its_trace(
    resolver: EntityResolver,
) -> None:
    inv = uuid4()
    a_record = finding(
        inv,
        FT.IP_ADDRESS,
        "192.0.2.10",
        hint=(EntityType.DOMAIN, "example.com", RelationType.RESOLVES_TO),
    )
    result = resolver.resolve([a_record])
    domain = only(result.entities, EntityType.DOMAIN)[0]
    assert domain.finding_ids == []  # nobody observed the domain itself...
    assert domain.attributes[IMPLIED_BY_KEY] == [a_record.id]  # ...the trace says why it exists
    assert result.finding_subject[a_record.id] == domain.id

    real = finding(inv, FT.DOMAIN, "example.com", source="crtsh")
    again = resolver.resolve([a_record, real])
    [dom] = only(again.entities, EntityType.DOMAIN)
    assert dom.finding_ids == [real.id]
    assert IMPLIED_BY_KEY not in dom.attributes


def test_subject_of_a_never_merge_type_prefers_the_same_source(resolver: EntityResolver) -> None:
    inv = uuid4()
    seed_person = finding(inv, FT.PERSON_NAME, "John Smith", source="user_seed")
    other_person = finding(inv, FT.PERSON_NAME, "John Smith", source="rdap")
    mail = finding(
        inv,
        FT.EMAIL,
        "john@example.com",
        source="user_seed",
        hint=(EntityType.PERSON, "john smith", RelationType.HAS_EMAIL),  # case differs
    )
    result = resolver.resolve([seed_person, other_person, mail])
    subject = next(e for e in result.entities if e.id == result.finding_subject[mail.id])
    assert subject.sources == {"user_seed"}
    assert len(only(result.entities, EntityType.PERSON)) == 2  # nothing implied: it existed


def test_candidates_use_blocking_and_ignore_unrelated_entities(resolver: EntityResolver) -> None:
    inv = uuid4()
    t = uuid4()
    result = resolver.resolve(
        [
            finding(inv, FT.PERSON_NAME, "John Smith", source="user_seed", target_id=t),
            finding(inv, FT.USERNAME, "johnsmith", source="github", target_id=t),
            finding(inv, FT.USERNAME, "zzzzzz", source="github", target_id=t),
            finding(inv, FT.DOMAIN, "example.com", target_id=t),
        ]
    )
    value_of = {e.id: e.normalized_value for e in result.entities}
    names = {frozenset({value_of[c.left], value_of[c.right]}) for c in result.candidates}
    assert names == {frozenset({"John Smith", "johnsmith"})}


def test_max_candidates_per_entity_is_enforced(cfg: EntityResolutionSection) -> None:
    capped = cfg.model_copy(update={"max_candidates_per_entity": 2, "review_threshold": 0.1})
    inv = uuid4()
    t = uuid4()
    # Every "<first>.smith" shares the blocking key "jsmith" => all 7 are compared pairwise.
    firsts = ["john", "jack", "jane", "jill", "jess", "joan", "jude"]
    findings = [
        finding(inv, FT.USERNAME, f"{first}.smith", source=f"src{i}", target_id=t)
        for i, first in enumerate(firsts)
    ]
    result = EntityResolver(capped).resolve(findings)
    counts: dict[UUID, int] = {}
    for c in result.candidates:
        for side in (c.left, c.right):
            counts[side] = counts.get(side, 0) + 1
    assert counts
    assert max(counts.values()) <= 2
    unlimited = EntityResolver(
        cfg.model_copy(update={"max_candidates_per_entity": 50, "review_threshold": 0.1})
    ).resolve(findings)
    assert len(unlimited.candidates) > len(result.candidates)


def test_synthetic_and_real_data_never_mix(resolver: EntityResolver) -> None:
    inv = uuid4()
    t = uuid4()
    real = finding(inv, FT.DOMAIN, "example.com", source="dns")
    demo = finding(inv, FT.DOMAIN, "example.com", source="dns", synthetic=True)
    real_user = finding(inv, FT.USERNAME, "johnsmith", source="github", target_id=t)
    demo_user = finding(inv, FT.USERNAME, "johnsmith", source="demo", target_id=t, synthetic=True)
    result = resolver.resolve([real, demo, real_user, demo_user])
    domains = only(result.entities, EntityType.DOMAIN)
    assert len(domains) == 2
    assert {d.is_synthetic for d in domains} == {True, False}
    assert result.candidates == []  # the same handle on both sides is not compared


def test_findings_of_two_investigations_are_rejected(resolver: EntityResolver) -> None:
    with pytest.raises(ValueError, match="different investigations"):
        resolver.resolve(
            [finding(uuid4(), FT.DOMAIN, "example.com"), finding(uuid4(), FT.DOMAIN, "example.org")]
        )
