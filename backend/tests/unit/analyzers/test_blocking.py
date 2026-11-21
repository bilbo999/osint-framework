from __future__ import annotations

from uuid import UUID

import pytest

from app.analyzers.blocking import (
    COMPARABLE_TYPES,
    blocking_keys,
    build_blocks,
    candidate_pairs,
    compact,
    handle_of,
    words,
)
from app.domain import EntityType


def test_compact_strips_accents_case_and_punctuation() -> None:
    assert compact("José O'Neil") == "joseoneil"
    assert words("Smith, John") == ["smith", "john"]


def test_handle_of_drops_plus_tag_and_platform_prefix() -> None:
    assert handle_of(EntityType.EMAIL, "john.smith+news@example.com") == "john.smith"
    assert handle_of(EntityType.USERNAME, "github:johnsmith") == "johnsmith"
    assert handle_of(EntityType.PERSON, "John Smith") == "John Smith"


def test_person_email_and_username_share_a_key() -> None:
    person = blocking_keys(EntityType.PERSON, "John Smith")
    email = blocking_keys(EntityType.EMAIL, "john.smith@gmail.com")
    username = blocking_keys(EntityType.USERNAME, "johnsmith")
    assert {"johnsmith", "jsmith"} <= person
    assert person & email & username == {"johnsmith"}
    assert person & email == {"johnsmith", "jsmith"}


def test_username_with_separators_also_gets_initial_plus_last() -> None:
    assert blocking_keys(EntityType.USERNAME, "john_smith") == {"johnsmith", "jsmith"}


def test_organization_key_is_its_joined_words() -> None:
    assert blocking_keys(EntityType.ORGANIZATION, "Example Corp.") == {"examplecorp"}


@pytest.mark.parametrize(
    "entity_type", [t for t in EntityType if t not in COMPARABLE_TYPES], ids=lambda t: t.value
)
def test_types_that_only_merge_exactly_have_no_keys(entity_type: EntityType) -> None:
    assert blocking_keys(entity_type, "example.com") == set()


def test_pairs_only_come_from_shared_blocks_and_are_unique_and_ordered() -> None:
    a, b, c, d = (UUID(int=i) for i in (1, 2, 3, 4))
    blocks = build_blocks({a: {"x", "y"}, b: {"x", "y"}, c: {"x"}, d: {"z"}})
    pairs = candidate_pairs(blocks)
    assert pairs == [(a, b), (a, c), (b, c)]  # (a,b) shares two blocks but appears once
    assert all(str(left) < str(right) for left, right in pairs)
