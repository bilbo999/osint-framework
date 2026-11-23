from __future__ import annotations

import math
from uuid import UUID, uuid4

import pytest

from app.analyzers.features import (
    FEATURE_NAMES,
    EntityProfile,
    build_profile,
    compute_cross_reference,
    compute_shared_context,
    compute_source_diversity,
    compute_string_similarity,
    score_pair,
    string_similarity,
    weighted_score,
)
from app.core.config import AppConfig, EntityResolutionSection
from app.domain import EntityType


@pytest.fixture
def cfg(app_config: AppConfig) -> EntityResolutionSection:
    return app_config.settings.entity_resolution


def profile(
    entity_type: EntityType,
    value: str,
    cfg: EntityResolutionSection,
    *,
    context: tuple[str, ...] = (),
    sources: tuple[str, ...] = ("dns",),
    names: tuple[str, ...] = (),
    entity_id: UUID | None = None,
) -> EntityProfile:
    return build_profile(
        entity_id or uuid4(),
        entity_type,
        value,
        context_keys=context,
        sources=sources,
        profile_names=names,
        generic_email_providers=cfg.generic_email_providers,
    )


@pytest.mark.parametrize("algorithm", ["jaro_winkler", "levenshtein", "token_set"])
def test_string_similarity_is_a_unit_interval_and_exact_is_one(algorithm: str) -> None:
    assert string_similarity("johnsmith", "johnsmith", algorithm) == 1.0
    assert 0.0 <= string_similarity("johnsmith", "janesmyth", algorithm) < 1.0
    assert string_similarity("", "johnsmith", algorithm) == 0.0


def test_the_configured_algorithm_matters() -> None:
    jw = string_similarity("johnsmith", "jsmith", "jaro_winkler")
    lev = string_similarity("johnsmith", "jsmith", "levenshtein")
    assert jw != lev


def test_source_diversity_counts_distinct_sources_and_saturates(
    cfg: EntityResolutionSection,
) -> None:
    one = profile(EntityType.USERNAME, "a", cfg, sources=("dns",))
    same = profile(EntityType.USERNAME, "a", cfg, sources=("dns",))
    other = profile(EntityType.USERNAME, "a", cfg, sources=("github",))
    many = profile(EntityType.USERNAME, "a", cfg, sources=("s1", "s2", "s3", "s4"))
    saturation = cfg.source_diversity_saturation
    assert compute_source_diversity(one, same, saturation) == pytest.approx(1 / saturation)
    assert compute_source_diversity(one, other, saturation) == pytest.approx(2 / saturation)
    assert compute_source_diversity(one, many, saturation) == 1.0


def test_shared_context_needs_a_shared_key(cfg: EntityResolutionSection) -> None:
    a = profile(EntityType.USERNAME, "a1", cfg, context=("t:1", "e:9"))
    b = profile(EntityType.PERSON, "A B", cfg, context=("t:1",))
    c = profile(EntityType.PERSON, "A B", cfg, context=("t:2",))
    assert compute_shared_context(a, b) == 1.0
    assert compute_shared_context(a, c) == 0.0


def test_generic_mail_providers_are_not_context(cfg: EntityResolutionSection) -> None:
    gmail_a = profile(EntityType.EMAIL, "ann@gmail.com", cfg)
    gmail_b = profile(EntityType.EMAIL, "bob@gmail.com", cfg)
    corp_a = profile(EntityType.EMAIL, "ann@example.com", cfg)
    corp_b = profile(EntityType.EMAIL, "bob@example.com", cfg)
    assert gmail_a.email_domain is None
    assert compute_shared_context(gmail_a, gmail_b) == 0.0
    assert compute_shared_context(corp_a, corp_b) == 1.0


def test_an_email_local_part_equal_to_a_username_is_measured_once(
    cfg: EntityResolutionSection,
) -> None:
    """The equality of the handles is `string_similarity`; `cross_reference` must not repeat it."""
    email = profile(EntityType.EMAIL, "john.smith@gmail.com", cfg)
    username = profile(EntityType.USERNAME, "johnsmith", cfg)
    assert compute_string_similarity(email, username, cfg.similarity_algorithm) == 1.0
    assert compute_cross_reference(email, username, cfg) == 0.0
    assert compute_cross_reference(username, email, cfg) == 0.0


def test_cross_reference_person_name_matches_profile_display_name(
    cfg: EntityResolutionSection,
) -> None:
    person = profile(EntityType.PERSON, "John Smith", cfg)
    account = profile(EntityType.USERNAME, "github:jsmith99", cfg, names=("John  Smith",))
    stranger = profile(EntityType.USERNAME, "github:zzz", cfg, names=("Maria Garcia",))
    assert compute_cross_reference(person, account, cfg) == 1.0
    assert compute_cross_reference(person, stranger, cfg) == 0.0


def test_score_is_the_weighted_sum_and_keeps_its_explanation(
    cfg: EntityResolutionSection,
) -> None:
    left = profile(EntityType.PERSON, "John Smith", cfg, context=("t:1",), sources=("seed",))
    right = profile(EntityType.USERNAME, "johnsmith", cfg, context=("t:1",), sources=("github",))
    match = score_pair(left, right, cfg)
    assert set(match.features) == set(FEATURE_NAMES)
    assert all(0.0 <= v <= 1.0 for v in match.features.values())
    assert match.weights == dict(cfg.feature_weights)
    expected = sum(cfg.feature_weights[n] * match.features[n] for n in FEATURE_NAMES)
    assert match.score == pytest.approx(expected, abs=1e-5)
    assert {match.left, match.right} == {left.id, right.id}
    assert str(match.left) < str(match.right)  # canonical order whatever the call order
    assert score_pair(right, left, cfg).score == match.score


def test_string_similarity_alone_never_reaches_the_link_threshold(
    cfg: EntityResolutionSection,
) -> None:
    """A common name matching perfectly is not enough: context or a cross reference is needed."""
    perfect_name_only = {"string_similarity": 1.0, "shared_context": 0.0}
    assert weighted_score(perfect_name_only, cfg.feature_weights) < cfg.link_threshold
    assert math.isclose(sum(cfg.feature_weights.values()), 1.0)


def test_a_bare_handle_match_stays_below_the_link_threshold(cfg: EntityResolutionSection) -> None:
    """`info@example.org` and `info`: identical strings, three sources, NO context or reference."""
    email = profile(EntityType.EMAIL, "info@example.org", cfg, sources=("hibp", "dns", "gravatar"))
    username = profile(EntityType.USERNAME, "info", cfg, sources=("github_api",))

    match = score_pair(email, username, cfg)

    assert match.features["string_similarity"] == 1.0
    assert match.features["shared_context"] == 0.0
    assert match.features["cross_reference"] == 0.0
    assert match.features["source_diversity"] == 1.0  # even with every source saturated
    assert cfg.review_threshold <= match.score < cfg.link_threshold  # a hidden candidate only


def test_the_same_pair_links_once_some_context_backs_it(cfg: EntityResolutionSection) -> None:
    email = profile(EntityType.EMAIL, "info@example.org", cfg, context=("t:1",), sources=("hibp",))
    username = profile(EntityType.USERNAME, "info", cfg, context=("t:1",), sources=("github_api",))

    assert score_pair(email, username, cfg).score >= cfg.link_threshold


def test_similarity_and_sources_alone_can_never_link(cfg: EntityResolutionSection) -> None:
    weights = cfg.feature_weights
    assert weights["string_similarity"] + weights["source_diversity"] < cfg.link_threshold
    best_without_context = weighted_score(
        {"string_similarity": 1.0, "shared_context": 0.0, "source_diversity": 1.0}, weights
    )
    assert best_without_context < cfg.link_threshold
