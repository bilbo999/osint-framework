"""EntityResolver: findings -> entities (+ scored candidate pairs). Pure: no I/O, no clock.

1. Exact merge. Findings with the same `(entity type, normalized_value)` become ONE entity, but
   only for the types in `auto_merge_entity_types`. Types in `never_auto_merge_entity_types`
   (person, organization, username) get one entity per reporting source: the same name coming
   from two sources may be two different people, so they are only ever *linked* (step 3).
2. Attributes and relation subjects. Findings that describe an entity (SPF, registration...)
   are attached to it as `attributes[finding_type] -> [finding ids]`; the subject of a
   `relation_hint` is looked up (or created, "implied by" that finding).
3. Candidates. Entities that share a blocking key are scored; pairs scoring at least
   `review_threshold` are returned. Scores are never combined transitively: A~B and B~C say
   nothing about A~C, which is scored (or not) on its own.

Synthetic (demo) and real data are never mixed: the flag is part of every entity's identity and
pairs across it are not compared.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from uuid import UUID

from pydantic import BaseModel, Field

from app.analyzers.blocking import COMPARABLE_TYPES, blocking_keys, build_blocks, candidate_pairs
from app.analyzers.features import EntityProfile, build_profile, score_pair
from app.analyzers.mapping import (
    HOST_SUBJECT_ATTRIBUTE_TYPES,
    finding_entity_type,
    host_entity_type,
    is_attribute_type,
)
from app.core.config import EntityResolutionSection
from app.domain.entity import Entity, MatchScore, entity_id
from app.domain.enums import EntityType, TargetType
from app.domain.finding import Finding
from app.domain.target import Target

IMPLIED_BY_KEY = "relation_hint_subject"

#: Finding metadata keys that carry a profile's display name (only present when the collector
#: was explicitly allowed to keep them).
_PROFILE_NAME_KEYS: tuple[str, ...] = ("name", "display_name")

_TARGET_ENTITY_TYPES: dict[TargetType, EntityType | None] = {
    TargetType.PERSON: EntityType.PERSON,
    TargetType.ORGANIZATION: EntityType.ORGANIZATION,
    TargetType.DOMAIN: None,  # domain or subdomain, decided by the value
    TargetType.IP_ADDRESS: EntityType.IP_ADDRESS,
    TargetType.EMAIL: EntityType.EMAIL,
    TargetType.USERNAME: EntityType.USERNAME,
    TargetType.PHONE: EntityType.PHONE,
    TargetType.URL: EntityType.URL,
}

_LOWERCASE_TYPES = frozenset({EntityType.DOMAIN, EntityType.SUBDOMAIN, EntityType.EMAIL})


class ResolutionResult(BaseModel):
    entities: list[Entity]
    candidates: list[MatchScore] = Field(description="Pairs scoring >= review_threshold.")
    #: finding -> the entity it IS (entity-typed findings only)
    finding_entity: dict[UUID, UUID] = Field(default_factory=dict)
    #: finding -> the entity it hangs from: relation_hint subject or owner of an attribute
    finding_subject: dict[UUID, UUID] = Field(default_factory=dict)


@dataclass(slots=True)
class _Run:
    cfg: EntityResolutionSection
    investigation_id: UUID
    by_id: dict[UUID, Finding]
    targets: Mapping[UUID, Target]
    never_merge: frozenset[EntityType]
    entities: dict[UUID, Entity] = field(default_factory=dict)
    index: dict[tuple[EntityType, str, bool], list[Entity]] = field(
        default_factory=lambda: defaultdict(list)
    )
    finding_entity: dict[UUID, UUID] = field(default_factory=dict)
    finding_subject: dict[UUID, UUID] = field(default_factory=dict)
    implied_by: dict[UUID, list[UUID]] = field(default_factory=lambda: defaultdict(list))
    in_progress: set[UUID] = field(default_factory=set)

    # ------------------------------------------------------------------------- entities
    def get_or_create(
        self,
        entity_type: EntityType,
        value: str,
        *,
        source: str,
        synthetic: bool,
        display: str | None = None,
    ) -> Entity:
        per_source = entity_type in self.never_merge
        eid = entity_id(
            self.investigation_id,
            entity_type,
            value,
            source=source if per_source else None,
            synthetic=synthetic,
        )
        existing = self.entities.get(eid)
        if existing is not None:
            return existing
        entity = Entity(
            id=eid,
            investigation_id=self.investigation_id,
            type=entity_type,
            normalized_value=value,
            display_value=(display or value).strip()[:4096] or value,
            is_synthetic=synthetic,
        )
        self.entities[eid] = entity
        self.index[(entity_type, value.casefold(), synthetic)].append(entity)
        return entity

    def lookup_subject(
        self, entity_type: EntityType, value: str, *, source: str, synthetic: bool
    ) -> Entity:
        """Existing entity for a relation subject, or a new one implied by the hint."""
        if entity_type in {EntityType.DOMAIN, EntityType.SUBDOMAIN}:
            entity_type = host_entity_type(value)
        clean = _clean(entity_type, value)
        candidates = self.index.get((entity_type, clean.casefold(), synthetic), [])
        if candidates:
            same_source = [e for e in candidates if source in e.sources]
            return min(same_source or candidates, key=lambda e: str(e.id))
        return self.get_or_create(entity_type, clean, source=source, synthetic=synthetic)

    # ----------------------------------------------------------------------- ownership
    def owner_of(self, finding: Finding) -> UUID | None:
        """The entity a finding hangs from (relation_hint subject / attribute owner)."""
        if finding.id in self.finding_subject:
            return self.finding_subject[finding.id]
        if finding.id in self.in_progress:  # derived_from cycle: give up on this branch
            return None
        self.in_progress.add(finding.id)
        try:
            owner = self._compute_owner(finding)
        finally:
            self.in_progress.discard(finding.id)
        if owner is not None:
            self.finding_subject[finding.id] = owner.id
            owner.sources.add(finding.source)
        return owner.id if owner else None

    def _compute_owner(self, finding: Finding) -> Entity | None:
        hint = finding.relation_hint
        if hint is not None:
            subject = self.lookup_subject(
                hint.subject_type,
                hint.subject_value,
                source=finding.source,
                synthetic=finding.is_synthetic,
            )
            self.implied_by[subject.id].append(finding.id)
            return subject
        if not is_attribute_type(finding.type):
            return None
        if finding.type in HOST_SUBJECT_ATTRIBUTE_TYPES:
            host = finding.normalized_value
            return self.lookup_subject(
                host_entity_type(host), host, source=finding.source, synthetic=finding.is_synthetic
            )
        for parent_id in finding.derived_from:
            parent = self.by_id.get(parent_id)
            if parent is None:
                continue
            owner_id = self.finding_entity.get(parent_id) or self.owner_of(parent)
            if owner_id is not None:
                return self.entities[owner_id]
        return self._target_entity(finding)

    def _target_entity(self, finding: Finding) -> Entity | None:
        target = self.targets.get(finding.target_id) if finding.target_id else None
        if target is None:
            return None
        entity_type = _TARGET_ENTITY_TYPES[target.type]
        if entity_type is None:
            entity_type = host_entity_type(target.value)
        return self.lookup_subject(
            entity_type, target.value, source=finding.source, synthetic=finding.is_synthetic
        )


def _clean(entity_type: EntityType, value: str) -> str:
    value = value.strip()
    return value.lower() if entity_type in _LOWERCASE_TYPES else value


class EntityResolver:
    def __init__(self, cfg: EntityResolutionSection) -> None:
        self._cfg = cfg
        self._never_merge = frozenset(cfg.never_auto_merge_entity_types)

    def resolve(
        self, findings: Sequence[Finding], targets: Mapping[UUID, Target] | None = None
    ) -> ResolutionResult:
        """Entities and candidate pairs for `findings` (all from ONE investigation).

        `targets` (by id) lets attribute findings without a relation hint find their subject.
        """
        if not findings:
            return ResolutionResult(entities=[], candidates=[])
        investigation_id = findings[0].investigation_id
        if any(f.investigation_id != investigation_id for f in findings):
            raise ValueError("findings belong to different investigations")
        ordered = sorted(findings, key=lambda f: (f.timestamp, str(f.id)))
        run = _Run(
            cfg=self._cfg,
            investigation_id=investigation_id,
            by_id={f.id: f for f in ordered},
            targets=targets or {},
            never_merge=self._never_merge,
        )
        self._merge_exact(run, ordered)
        self._attach(run, ordered)
        for entity_id_, implied in run.implied_by.items():
            entity = run.entities[entity_id_]
            if not entity.finding_ids:
                entity.attributes[IMPLIED_BY_KEY] = sorted(set(implied), key=str)
        entities = sorted(
            run.entities.values(), key=lambda e: (e.type.value, e.normalized_value, str(e.id))
        )
        return ResolutionResult(
            entities=entities,
            candidates=self._candidates(run, entities),
            finding_entity=run.finding_entity,
            finding_subject=run.finding_subject,
        )

    # ------------------------------------------------------------------------- step 1
    @staticmethod
    def _merge_exact(run: _Run, ordered: Sequence[Finding]) -> None:
        for finding in ordered:
            entity_type = finding_entity_type(finding)
            if entity_type is None:
                continue
            entity = run.get_or_create(
                entity_type,
                finding.normalized_value,
                source=finding.source,
                synthetic=finding.is_synthetic,
                display=finding.value,
            )
            entity.finding_ids.append(finding.id)
            entity.sources.add(finding.source)
            run.finding_entity[finding.id] = entity.id

    # ------------------------------------------------------------------------- step 2
    @staticmethod
    def _attach(run: _Run, ordered: Sequence[Finding]) -> None:
        for finding in ordered:
            owner_id = run.owner_of(finding)
            if owner_id is not None and is_attribute_type(finding.type):
                run.entities[owner_id].attributes.setdefault(finding.type.value, []).append(
                    finding.id
                )

    # ------------------------------------------------------------------------- step 3
    def _candidates(self, run: _Run, entities: Sequence[Entity]) -> list[MatchScore]:
        pool = [e for e in entities if e.type in COMPARABLE_TYPES]
        profiles = {e.id: self._profile(run, e) for e in pool}
        keys = {e.id: blocking_keys(e.type, e.normalized_value) for e in pool}
        scored: list[MatchScore] = []
        for left_id, right_id in candidate_pairs(build_blocks(keys)):
            left, right = run.entities[left_id], run.entities[right_id]
            if left.is_synthetic != right.is_synthetic:
                continue  # demo and real data never mix
            score = score_pair(profiles[left_id], profiles[right_id], self._cfg)
            if score.score >= self._cfg.review_threshold:
                scored.append(score)
        return self._cap_per_entity(scored)

    def _cap_per_entity(self, scored: list[MatchScore]) -> list[MatchScore]:
        limit = self._cfg.max_candidates_per_entity
        taken: dict[UUID, int] = defaultdict(int)
        kept: list[MatchScore] = []
        for match in sorted(scored, key=lambda m: (-m.score, str(m.left), str(m.right))):
            if taken[match.left] >= limit or taken[match.right] >= limit:
                continue
            taken[match.left] += 1
            taken[match.right] += 1
            kept.append(match)
        return kept

    def _profile(self, run: _Run, entity: Entity) -> EntityProfile:
        related = [
            *entity.finding_ids,
            *(fid for ids in entity.attributes.values() for fid in ids),
        ]
        context: set[str] = set()
        names: list[str] = []
        # Independent sources of what the entity IS (its own findings): the sources of the
        # attributes hanging from it say nothing about a pair, and what the user typed is not
        # an independent source (ADR-021 (2)).
        own_sources = {
            f.source for f in (run.by_id[fid] for fid in entity.finding_ids) if not f.is_user_seed
        }
        for fid in related:
            finding = run.by_id[fid]
            context.add(f"d:{finding.id}")
            context.update(f"d:{parent}" for parent in finding.derived_from)
            if finding.target_id is not None:
                context.add(f"t:{finding.target_id}")
            if finding.evidence_id is not None:
                context.add(f"e:{finding.evidence_id}")
            for key in _PROFILE_NAME_KEYS:
                shown = finding.metadata.get(key)
                if isinstance(shown, str) and shown.strip():
                    names.append(shown)
        return build_profile(
            entity.id,
            entity.type,
            entity.normalized_value,
            context_keys=context,
            sources=own_sources,
            profile_names=names,
            generic_email_providers=self._cfg.generic_email_providers,
        )
