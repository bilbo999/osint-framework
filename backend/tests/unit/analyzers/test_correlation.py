from __future__ import annotations

from uuid import UUID, uuid4

import pytest

from app.analyzers.correlation import CorrelationEngine, CorrelationResult, canonical_value
from app.analyzers.entity_resolution import EntityResolver, ResolutionResult
from app.core.config import AppConfig, EntityResolutionSection
from app.domain import EntityType, Finding, FindingType, ProvenanceKind, RelationType
from app.domain.entity import MATCH_SCORE_KEY, Entity, MatchScore, entity_id
from tests.unit.analyzers.builders import finding

FT = FindingType


@pytest.fixture
def cfg(app_config: AppConfig) -> EntityResolutionSection:
    return app_config.settings.entity_resolution


def run(
    cfg: EntityResolutionSection, findings: list[Finding]
) -> tuple[ResolutionResult, CorrelationResult]:
    resolution = EntityResolver(cfg).resolve(findings)
    return resolution, CorrelationEngine(cfg).correlate(findings, resolution)


def specs_example(inv: UUID) -> list[Finding]:
    """SPECS.md section 8: John Smith / john.smith@gmail.com / johnsmith / example.com."""
    t = uuid4()
    return [
        finding(inv, FT.PERSON_NAME, "John Smith", source="user_seed", target_id=t),
        finding(inv, FT.EMAIL, "john.smith@gmail.com", source="gravatar", target_id=t),
        finding(inv, FT.USERNAME, "johnsmith", source="github", target_id=t),
        finding(inv, FT.DOMAIN, "example.com", source="dns", target_id=t),
    ]


# ------------------------------------------------------------------------- SPECS example
def test_specs_example_four_entities_potential_links_and_no_merge(
    cfg: EntityResolutionSection,
) -> None:
    findings = specs_example(uuid4())
    resolution, result = run(cfg, findings)

    assert len(resolution.entities) == 4  # nothing was merged
    assert {e.type for e in resolution.entities} == {
        EntityType.PERSON,
        EntityType.EMAIL,
        EntityType.USERNAME,
        EntityType.DOMAIN,
    }
    assert all(len(e.finding_ids) == 1 for e in resolution.entities)

    links = result.relationships
    assert links
    assert all(r.type is RelationType.POSSIBLY_SAME_AS for r in links)
    by_id = {f.id for f in findings}
    for link in links:
        assert link.provenance_kind is ProvenanceKind.CORRELATED  # an inference, not a fact
        assert link.created_by == "correlation"
        assert link.evidence
        assert {e.finding_id for e in link.evidence} <= by_id
        assert MATCH_SCORE_KEY in link.metadata
        assert link.metadata["inference"] is True
        explained = link.metadata[MATCH_SCORE_KEY]
        assert isinstance(explained, dict)
        assert set(explained) == {"features", "weights", "score"}
    domain = next(e for e in resolution.entities if e.type is EntityType.DOMAIN)
    assert all(domain.id not in (r.source_entity_id, r.target_entity_id) for r in links)


def test_nothing_computed_here_is_observed(cfg: EntityResolutionSection) -> None:
    findings = specs_example(uuid4())
    _, result = run(cfg, findings)
    computed = [r for r in result.relationships if r.created_by == "correlation"]
    assert computed
    assert ProvenanceKind.OBSERVED not in {r.provenance_kind for r in computed}


# ------------------------------------------------------------------------------ thresholds
def _pair(inv: UUID) -> list[Finding]:
    """A pair whose score sits between the thresholds (no shared context, no cross reference)."""
    return [
        finding(inv, FT.PERSON_NAME, "John Smith", source="user_seed"),
        finding(inv, FT.USERNAME, "jsmith", source="github"),
    ]


def test_thresholds_decide_between_link_candidate_and_nothing(
    cfg: EntityResolutionSection,
) -> None:
    findings = _pair(uuid4())
    base = EntityResolver(cfg).resolve(findings)
    [only_candidate] = base.candidates
    score = only_candidate.score
    assert cfg.review_threshold <= score < cfg.link_threshold  # the setup of this test

    # between review and link: a hidden candidate, no relationship
    _, result = run(cfg, findings)
    assert result.relationships == []

    # at or above link_threshold: a relationship (same data, only the config changed)
    lowered = cfg.model_copy(update={"link_threshold": score, "review_threshold": score - 0.1})
    resolution, result = run(lowered, findings)
    assert len(resolution.candidates) == 1
    assert [r.type for r in result.relationships] == [RelationType.POSSIBLY_SAME_AS]

    # below review_threshold: nothing at all
    raised = cfg.model_copy(update={"review_threshold": score + 0.05, "link_threshold": 0.99})
    resolution, result = run(raised, findings)
    assert resolution.candidates == []
    assert result.relationships == []


def test_a_common_name_alone_never_links(cfg: EntityResolutionSection) -> None:
    """Perfect string match, different targets, one source: context or reference is missing."""
    inv = uuid4()
    findings = [
        finding(inv, FT.PERSON_NAME, "John Smith", source="rdap", target_id=uuid4()),
        finding(inv, FT.USERNAME, "johnsmith", source="rdap", target_id=uuid4()),
    ]
    _, result = run(cfg, findings)
    assert result.relationships == []


def test_no_transitivity_between_pairs(cfg: EntityResolutionSection) -> None:
    """A~B and B~C are links; A~C was never scored, so it is not invented."""
    inv = uuid4()
    ids = [entity_id(inv, EntityType.USERNAME, v) for v in ("a", "b", "c")]
    entities = [
        Entity(
            id=i,
            investigation_id=inv,
            type=EntityType.USERNAME,
            normalized_value=v,
            display_value=v,
            finding_ids=[f.id],
            sources={"github"},
        )
        for i, v, f in zip(ids, "abc", (finding(inv, FT.USERNAME, v) for v in "abc"), strict=True)
    ]
    findings = [finding(inv, FT.USERNAME, v) for v in "abc"]
    for entity, f in zip(entities, findings, strict=True):
        entity.finding_ids = [f.id]

    def match(left: UUID, right: UUID) -> MatchScore:
        first, second = sorted((left, right), key=str)
        return MatchScore(
            left=first,
            right=second,
            features={"string_similarity": 1.0},
            weights={"string_similarity": 1.0},
            score=0.9,
        )

    resolution = ResolutionResult(
        entities=entities, candidates=[match(ids[0], ids[1]), match(ids[1], ids[2])]
    )
    result = CorrelationEngine(cfg).correlate(findings, resolution)
    pairs = {frozenset({r.source_entity_id, r.target_entity_id}) for r in result.relationships}
    assert pairs == {frozenset({ids[0], ids[1]}), frozenset({ids[1], ids[2]})}
    assert frozenset({ids[0], ids[2]}) not in pairs


def test_possibly_same_as_is_stored_once_in_canonical_order(cfg: EntityResolutionSection) -> None:
    findings = specs_example(uuid4())
    _, first = run(cfg, findings)
    _, second = run(cfg, list(reversed(findings)))
    assert [r.id for r in first.relationships] == [r.id for r in second.relationships]
    for r in first.relationships:
        assert str(r.source_entity_id) < str(r.target_entity_id)


# ------------------------------------------------------------------------ stated relations
def test_dns_relation_hint_becomes_an_observed_resolves_to(cfg: EntityResolutionSection) -> None:
    inv = uuid4()
    a_record = finding(
        inv,
        FT.IP_ADDRESS,
        "192.0.2.10",
        source="dns",
        collector="dns_records",
        hint=(EntityType.DOMAIN, "example.com", RelationType.RESOLVES_TO),
    )
    resolution, result = run(cfg, [a_record])
    [rel] = result.relationships
    assert rel.type is RelationType.RESOLVES_TO
    assert rel.provenance_kind is ProvenanceKind.OBSERVED
    assert rel.created_by == "collector:dns_records"
    assert [e.finding_id for e in rel.evidence] == [a_record.id]
    by_id = {e.id: e for e in resolution.entities}
    assert by_id[rel.source_entity_id].normalized_value == "example.com"
    assert by_id[rel.target_entity_id].normalized_value == "192.0.2.10"


def test_same_edge_stated_twice_is_one_relationship_with_both_evidences(
    cfg: EntityResolutionSection,
) -> None:
    inv = uuid4()
    hint = (EntityType.DOMAIN, "example.com", RelationType.RESOLVES_TO)
    a = finding(inv, FT.IP_ADDRESS, "192.0.2.10", source="dns", hint=hint)
    b = finding(inv, FT.IP_ADDRESS, "192.0.2.10", source="other", hint=hint)
    _, result = run(cfg, [a, b])
    [rel] = result.relationships
    assert {e.finding_id for e in rel.evidence} == {a.id, b.id}
    assert rel.metadata["sources"] == ["dns", "other"]


def test_a_relation_stated_only_by_derived_findings_is_derived_not_observed(
    cfg: EntityResolutionSection,
) -> None:
    inv = uuid4()
    parent = finding(inv, FT.EMAIL, "ann@example.com", source="seed")
    derived = finding(
        inv,
        FT.DOMAIN,
        "example.com",
        source="email_basics",
        derived_from=[parent.id],
        kind=ProvenanceKind.DERIVED,
        hint=(EntityType.EMAIL, "ann@example.com", RelationType.ASSOCIATED_WITH),
    )
    _, result = run(cfg, [parent, derived])
    [rel] = result.relationships
    assert rel.provenance_kind is ProvenanceKind.DERIVED


# ------------------------------------------------------------------------- corroboration
def test_same_value_from_two_sources_is_corroborated(cfg: EntityResolutionSection) -> None:
    inv = uuid4()
    a = finding(inv, FT.DOMAIN, "example.com", source="dns")
    b = finding(inv, FT.DOMAIN, "example.com", source="crtsh")
    lonely = finding(inv, FT.DOMAIN, "example.org", source="dns")
    _, result = run(cfg, [a, b, lonely])
    assert result.corroborations == {a.id: [b.id], b.id: [a.id]}


def test_the_same_source_twice_does_not_corroborate_itself(cfg: EntityResolutionSection) -> None:
    inv = uuid4()
    findings = [finding(inv, FT.DOMAIN, "example.com", source="dns") for _ in range(2)]
    _, result = run(cfg, findings)
    assert result.corroborations == {}


def test_attributes_are_corroborated_per_entity_and_value(cfg: EntityResolutionSection) -> None:
    inv = uuid4()
    hint = (EntityType.DOMAIN, "example.com", RelationType.ASSOCIATED_WITH)
    one = finding(inv, FT.SPF_POLICY, "v=spf1 -all", source="dns", hint=hint)
    two = finding(inv, FT.SPF_POLICY, "v=spf1 -all", source="mail_security", hint=hint)
    other = finding(inv, FT.SPF_POLICY, "v=spf1 ~all", source="third", hint=hint)
    _, result = run(cfg, [one, two, other])
    assert result.corroborations == {one.id: [two.id], two.id: [one.id]}


# ---------------------------------------------------------------------------- conflicts
def registration(inv: UUID, source: str, registrar: str | None) -> Finding:
    return finding(
        inv,
        FT.DOMAIN_REGISTRATION,
        "example.com",
        source=source,
        metadata={"registrar": registrar},
    )


def test_two_different_registrars_make_one_conflict_keeping_both(
    cfg: EntityResolutionSection,
) -> None:
    inv = uuid4()
    a = registration(inv, "rdap", "Example Registrar, Inc.")
    b = registration(inv, "whois_mirror", "Other Registrar LLC")
    resolution, result = run(cfg, [a, b])
    [conflict] = result.conflicts
    assert conflict.attribute == "registrar"
    assert set(conflict.finding_ids) == {a.id, b.id}
    assert set(conflict.values) == {"Example Registrar, Inc.", "Other Registrar LLC"}
    assert conflict.entity_id == resolution.entities[0].id
    # nothing was discarded: both findings stay attached to the entity
    assert set(resolution.entities[0].attributes["domain_registration"]) == {a.id, b.id}


@pytest.mark.parametrize(
    ("second_source", "second_registrar"),
    [
        ("whois_mirror", "  example registrar, inc. "),  # same value, different formatting
        ("whois_mirror", None),  # the other source does not report a registrar
        ("rdap", "Other Registrar LLC"),  # one source only: not a disagreement between sources
    ],
)
def test_no_conflict_when_sources_agree_or_one_source_speaks(
    cfg: EntityResolutionSection, second_source: str, second_registrar: str | None
) -> None:
    inv = uuid4()
    findings = [
        registration(inv, "rdap", "Example Registrar, Inc."),
        registration(inv, second_source, second_registrar),
    ]
    _, result = run(cfg, findings)
    assert result.conflicts == []


def _cert(inv: UUID, source: str, not_after: str) -> Finding:
    return finding(
        inv,
        FT.CERTIFICATE,
        "0a1b2c",
        source=source,
        metadata={"not_after": not_after},
        hint=(EntityType.DOMAIN, "example.com", RelationType.HAS_CERTIFICATE),
    )


def test_certificate_expiry_conflicts_only_for_a_different_instant(
    cfg: EntityResolutionSection,
) -> None:
    inv = uuid4()
    same_instant = [
        _cert(inv, "tls", "2027-01-01T00:00:00+00:00"),
        _cert(inv, "crtsh", "2027-01-01T00:00:00"),  # naive = UTC
    ]
    assert run(cfg, same_instant)[1].conflicts == []
    different = [
        _cert(inv, "tls", "2027-01-01T00:00:00+00:00"),
        _cert(inv, "crtsh", "2027-02-01T00:00:00"),
    ]
    [conflict] = run(cfg, different)[1].conflicts
    assert conflict.attribute == "certificate_not_after"


def test_asn_disagreement_between_sources_is_a_conflict_on_the_ip(
    cfg: EntityResolutionSection,
) -> None:
    inv = uuid4()
    hint = (EntityType.IP_ADDRESS, "192.0.2.10", RelationType.ANNOUNCED_BY)
    findings = [
        finding(inv, FT.AUTONOMOUS_SYSTEM, "AS64500", source="cymru", hint=hint),
        finding(inv, FT.AUTONOMOUS_SYSTEM, "AS64501", source="rdap_ip", hint=hint),
    ]
    resolution, result = run(cfg, findings)
    [conflict] = result.conflicts
    ip = next(e for e in resolution.entities if e.type is EntityType.IP_ADDRESS)
    assert conflict.attribute == "asn"
    assert conflict.entity_id == ip.id


def test_country_of_different_basis_is_not_comparable(cfg: EntityResolutionSection) -> None:
    inv = uuid4()
    hint = (EntityType.IP_ADDRESS, "192.0.2.10", RelationType.ASSOCIATED_WITH)
    registered = finding(
        inv, FT.GEOLOCATION, "US", source="rdap_ip", hint=hint, metadata={"basis": "registration"}
    )
    located = finding(
        inv,
        FT.GEOLOCATION,
        "FR, Paris",
        source="geoip",
        hint=hint,
        metadata={"basis": "geoip_database", "country_iso": "FR"},
    )
    assert run(cfg, [registered, located])[1].conflicts == []


def test_canonical_value() -> None:
    assert canonical_value("  ACME  ") == "acme"
    assert canonical_value("2027-01-01T00:00:00Z") == canonical_value("2027-01-01T01:00:00+01:00")
    assert canonical_value("2027-13-45xx") == "2027-13-45xx"


# ------------------------------------------------------------------ review 1, M1 (bare handles)
def _info_pair(inv: UUID, *, same_target: bool) -> list[Finding]:
    """`info@example.org` (enriched by three sources) and the username `info`."""
    mail_target, user_target = (uuid4(), uuid4()) if not same_target else (t := uuid4(), t)
    mailbox = (EntityType.EMAIL, "info@example.org", RelationType.ASSOCIATED_WITH)
    return [
        finding(inv, FT.EMAIL, "info@example.org", source="hibp", target_id=mail_target),
        # attributes of the mailbox from other sources: they must not count as sources of the PAIR
        finding(
            inv, FT.EMAIL_VALIDATION, "valid", source="dns", target_id=mail_target, hint=mailbox
        ),
        finding(
            inv,
            FT.GRAVATAR_PROFILE,
            "abc123",
            source="gravatar",
            target_id=mail_target,
            hint=mailbox,
        ),
        finding(inv, FT.USERNAME, "info", source="github_api", target_id=user_target),
    ]


def test_a_bare_handle_match_is_only_a_hidden_candidate(cfg: EntityResolutionSection) -> None:
    resolution, result = run(cfg, _info_pair(uuid4(), same_target=False))

    assert result.relationships == []  # no link: nothing but the string backs it
    [candidate] = resolution.candidates
    assert candidate.features["string_similarity"] == 1.0
    assert candidate.features["shared_context"] == 0.0
    assert candidate.features["cross_reference"] == 0.0
    assert candidate.features["source_diversity"] == pytest.approx(
        2 / cfg.source_diversity_saturation
    )
    assert cfg.review_threshold <= candidate.score < cfg.link_threshold


def test_the_same_handles_on_the_same_target_do_link(cfg: EntityResolutionSection) -> None:
    _, result = run(cfg, _info_pair(uuid4(), same_target=True))

    [link] = result.relationships
    assert link.type is RelationType.POSSIBLY_SAME_AS
    assert link.provenance_kind is ProvenanceKind.CORRELATED  # still an inference


def test_what_the_user_typed_is_not_an_independent_source_of_a_pair(
    cfg: EntityResolutionSection,
) -> None:
    inv, t = uuid4(), uuid4()
    findings = [
        finding(
            inv,
            FT.EMAIL,
            "ann.lee@example.org",
            source="seed_pivot",
            target_id=t,
            metadata={"origin": "user_seed"},
        ),
        finding(
            inv,
            FT.USERNAME,
            "annlee",
            source="seed_pivot",
            target_id=t,
            metadata={"origin": "user_seed"},
        ),
    ]

    [candidate] = EntityResolver(cfg).resolve(findings).candidates

    assert candidate.features["source_diversity"] == 0.0


def test_specs_example_links_come_from_context_not_from_the_strings_alone(
    cfg: EntityResolutionSection,
) -> None:
    findings = specs_example(uuid4())
    resolution, result = run(cfg, findings)
    value_of = {e.id: e.normalized_value for e in resolution.entities}
    linked = {
        frozenset({value_of[r.source_entity_id], value_of[r.target_entity_id]})
        for r in result.relationships
    }

    assert frozenset({"John Smith", "johnsmith"}) in linked
    assert frozenset({"john.smith@gmail.com", "johnsmith"}) in linked
    for match in resolution.candidates:
        if match.score >= cfg.link_threshold:
            assert (
                match.features["shared_context"] == 1.0 or match.features["cross_reference"] == 1.0
            )

    # the same findings without their shared target: strings alone, nothing is linked
    scattered = [f.model_copy(update={"target_id": uuid4()}) for f in findings]
    _, alone = run(cfg, scattered)
    assert alone.relationships == []
