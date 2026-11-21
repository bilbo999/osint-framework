"""Blocking: cheap keys that decide which entities are worth comparing (docs/architecture.md A.4).

Only entities that share at least one key are scored, so the cost is bounded by block size
instead of growing with the square of all entities.

Keys are comparable *across* types: the e-mail ``john.smith@gmail.com``, the username
``johnsmith`` and the person ``John Smith`` all produce the key ``johnsmith``.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping
from itertools import combinations
from uuid import UUID

from app.domain.enums import EntityType

#: Entity types that take part in fuzzy comparison. Hosts, IPs, certificates... only merge exactly.
COMPARABLE_TYPES: frozenset[EntityType] = frozenset(
    {EntityType.PERSON, EntityType.ORGANIZATION, EntityType.USERNAME, EntityType.EMAIL}
)

_SEPARATORS = re.compile(r"[._\-\s]+")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def compact(text: str) -> str:
    """Lower-case, accents stripped, only [a-z0-9]: ``"José O'Neil"`` -> ``"joseoneil"``."""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_text = "".join(c for c in decomposed if not unicodedata.combining(c))
    return _NON_ALNUM.sub("", ascii_text.lower())


def words(text: str) -> list[str]:
    """Alphanumeric words of a name, accents stripped (``"Smith, John"`` -> ``["smith","john"]``)."""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_text = "".join(c for c in decomposed if not unicodedata.combining(c)).lower()
    return [w for w in re.split(r"[^a-z0-9]+", ascii_text) if w]


def handle_of(entity_type: EntityType, normalized_value: str) -> str:
    """The comparable "handle" of an entity: e-mail local part (without ``+tag``), username
    without its ``platform:`` prefix, or the value itself for names."""
    if entity_type is EntityType.EMAIL:
        return normalized_value.split("@", 1)[0].split("+", 1)[0]
    if entity_type is EntityType.USERNAME:
        return normalized_value.rsplit(":", 1)[-1]
    return normalized_value


def _initial_plus_last(parts: list[str]) -> set[str]:
    if len(parts) >= 2 and parts[0] and parts[-1]:
        return {parts[0][0] + parts[-1]}
    return set()


def blocking_keys(entity_type: EntityType, normalized_value: str) -> set[str]:
    """Keys for `entity_type`; empty for types that are never compared fuzzily."""
    if entity_type not in COMPARABLE_TYPES:
        return set()
    if entity_type in {EntityType.PERSON, EntityType.ORGANIZATION}:
        parts = words(normalized_value)
        keys = {"".join(parts)} if parts else set()
        if entity_type is EntityType.PERSON:
            keys |= _initial_plus_last(parts)  # "John Smith" -> "jsmith"
        return keys
    handle = handle_of(entity_type, normalized_value)
    parts = [compact(p) for p in _SEPARATORS.split(handle)]
    parts = [p for p in parts if p]
    keys = {compact(handle)} if compact(handle) else set()
    keys |= _initial_plus_last(parts)  # "john.smith" -> "jsmith"
    return keys


def build_blocks(keys_by_entity: Mapping[UUID, Iterable[str]]) -> dict[str, list[UUID]]:
    blocks: dict[str, list[UUID]] = defaultdict(list)
    for entity_id, keys in keys_by_entity.items():
        for key in keys:
            blocks[key].append(entity_id)
    return {key: sorted(ids, key=str) for key, ids in sorted(blocks.items())}


def candidate_pairs(blocks: Mapping[str, list[UUID]]) -> list[tuple[UUID, UUID]]:
    """Unique unordered pairs that share a block, in a deterministic order (left < right)."""
    pairs: set[tuple[UUID, UUID]] = set()
    for members in blocks.values():
        for left, right in combinations(members, 2):
            pairs.add((left, right) if str(left) < str(right) else (right, left))
    return sorted(pairs, key=lambda p: (str(p[0]), str(p[1])))
