"""Match features between two entities, each a number in [0, 1] (docs/phases/phase-05.md).

    string_similarity  how alike the compared strings are (algorithm from the config)
    shared_context     they share a target, evidence, a derivation, or a non-generic e-mail domain
    source_diversity   how many independent sources report the pair's own findings
                       (distinct sources / saturation); what the user typed never counts
    cross_reference    evidence from OUTSIDE the two strings: a person's name that matches the
                       display name of a profile (ADR-025)

Every feature measures a different thing. In particular the equality of an e-mail local part and
a username is measured ONCE, by `string_similarity`: repeating it in `cross_reference` or letting
enriched attributes inflate `source_diversity` made a bare handle match (`info@x.org` / `info`)
reach `link_threshold` with no context at all (review 1, M1).

The weighted sum is the `MatchScore`; the weights come from `entity_resolution.feature_weights`
(config validation keeps `string_similarity + source_diversity` weights below `link_threshold`:
similarity alone can never link).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from uuid import UUID

from rapidfuzz import fuzz
from rapidfuzz.distance import JaroWinkler, Levenshtein

from app.analyzers.blocking import compact, handle_of, words
from app.core.config import EntityResolutionSection
from app.domain.entity import MatchScore
from app.domain.enums import EntityType

FEATURE_NAMES: tuple[str, ...] = (
    "string_similarity",
    "shared_context",
    "source_diversity",
    "cross_reference",
)


@dataclass(frozen=True, slots=True)
class EntityProfile:
    """Everything the features need to know about one entity (built once, compared many times)."""

    id: UUID
    type: EntityType
    compact: str
    spaced: str
    email_domain: str | None  # None for generic providers: they are not evidence of anything
    context_keys: frozenset[str]
    #: independent sources of the entity's OWN findings (not of its attributes, not user input)
    sources: frozenset[str]
    profile_names: frozenset[str] = field(default_factory=frozenset)


def build_profile(
    entity_id: UUID,
    entity_type: EntityType,
    normalized_value: str,
    *,
    context_keys: Collection[str],
    sources: Collection[str],
    profile_names: Collection[str],
    generic_email_providers: Collection[str],
) -> EntityProfile:
    handle = handle_of(entity_type, normalized_value)
    domain: str | None = None
    if entity_type is EntityType.EMAIL and "@" in normalized_value:
        candidate = normalized_value.rsplit("@", 1)[1].lower()
        generic = {p.lower() for p in generic_email_providers}
        domain = None if candidate in generic else candidate
    return EntityProfile(
        id=entity_id,
        type=entity_type,
        compact=compact(handle),
        spaced=" ".join(words(normalized_value)),
        email_domain=domain,
        context_keys=frozenset(context_keys),
        sources=frozenset(sources),
        profile_names=frozenset(n for n in (compact(p) for p in profile_names) if n),
    )


def string_similarity(left: str, right: str, algorithm: str) -> float:
    """Similarity in [0, 1] between two prepared strings (empty strings never match)."""
    if not left or not right:
        return 0.0
    if algorithm == "levenshtein":
        value = Levenshtein.normalized_similarity(left, right)
    elif algorithm == "token_set":
        value = fuzz.token_set_ratio(left, right) / 100.0
    else:
        value = JaroWinkler.normalized_similarity(left, right)
    return max(0.0, min(1.0, float(value)))


def _is_name(profile: EntityProfile) -> bool:
    return profile.type in {EntityType.PERSON, EntityType.ORGANIZATION}


def compute_string_similarity(left: EntityProfile, right: EntityProfile, algorithm: str) -> float:
    # Token-set ignores word order but needs words: only meaningful between two names.
    if algorithm == "token_set" and _is_name(left) and _is_name(right):
        return string_similarity(left.spaced, right.spaced, algorithm)
    return string_similarity(left.compact, right.compact, algorithm)


def compute_shared_context(left: EntityProfile, right: EntityProfile) -> float:
    if left.context_keys & right.context_keys:
        return 1.0
    if left.email_domain is not None and left.email_domain == right.email_domain:
        return 1.0  # two mailboxes of the same (non-generic) organisation
    return 0.0


def compute_source_diversity(left: EntityProfile, right: EntityProfile, saturation: int) -> float:
    return min(1.0, len(left.sources | right.sources) / saturation)


def _name_matches_profile(
    name: EntityProfile, other: EntityProfile, cfg: EntityResolutionSection
) -> bool:
    if name.type is not EntityType.PERSON:
        return False
    return any(
        string_similarity(name.compact, shown, cfg.similarity_algorithm) >= cfg.link_threshold
        for shown in other.profile_names
    )


def compute_cross_reference(
    left: EntityProfile, right: EntityProfile, cfg: EntityResolutionSection
) -> float:
    if _name_matches_profile(left, right, cfg) or _name_matches_profile(right, left, cfg):
        return 1.0
    return 0.0


def compute_features(
    left: EntityProfile, right: EntityProfile, cfg: EntityResolutionSection
) -> dict[str, float]:
    return {
        "string_similarity": compute_string_similarity(left, right, cfg.similarity_algorithm),
        "shared_context": compute_shared_context(left, right),
        "source_diversity": compute_source_diversity(left, right, cfg.source_diversity_saturation),
        "cross_reference": compute_cross_reference(left, right, cfg),
    }


def weighted_score(features: Mapping[str, float], weights: Mapping[str, float]) -> float:
    total = sum(weights.get(name, 0.0) * value for name, value in features.items())
    return round(max(0.0, min(1.0, total)), 6)


def score_pair(
    left: EntityProfile, right: EntityProfile, cfg: EntityResolutionSection
) -> MatchScore:
    """Full, explainable score: features, the weights applied and the weighted sum."""
    features = compute_features(left, right, cfg)
    weights = dict(cfg.feature_weights)
    first, second = sorted((left.id, right.id), key=str)
    return MatchScore(
        left=first,
        right=second,
        features={name: round(value, 6) for name, value in features.items()},
        weights=weights,
        score=weighted_score(features, weights),
    )
