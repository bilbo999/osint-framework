"""CorrelationEngine: relationships, corroboration and conflicts. Pure: no I/O.

* Stated relationships: every `relation_hint` becomes `subject --relation--> entity` with the
  hinting findings as evidence. It is OBSERVED when at least one of them is an observed fact and
  DERIVED when all are deterministic derivations; nothing computed here is ever OBSERVED.
* Potential relationships: a candidate pair scoring >= `link_threshold` becomes a CORRELATED
  `POSSIBLY_SAME_AS` carrying the findings of both sides and the full `MatchScore`. Pairs between
  `review_threshold` and `link_threshold` stay candidates; this engine never promotes them.
* Corroboration: the same `(entity, attribute, value)` reported by >= 2 distinct sources.
* Conflicts: a functional attribute (registrar, country, ASN, certificate expiry...) with
  different values reported by different sources. Both values are kept.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.analyzers.entity_resolution import ResolutionResult
from app.core.config import EntityResolutionSection, FunctionalAttribute
from app.domain.entity import (
    COLLECTOR_ACTOR_PREFIX,
    CORRELATION_ACTOR,
    MATCH_SCORE_KEY,
    Conflict,
    Entity,
    Relationship,
    RelationshipEvidence,
    conflict_id,
    relationship_id,
)
from app.domain.enums import ProvenanceKind, RelationType
from app.domain.finding import Finding

_ISO_MIN_LENGTH = 10  # "YYYY-MM-DD"


class CorrelationResult(BaseModel):
    relationships: list[Relationship]
    #: finding id -> findings from OTHER sources that report the same thing
    corroborations: dict[UUID, list[UUID]] = Field(default_factory=dict)
    conflicts: list[Conflict]


def canonical_value(text: str) -> str:
    """Comparison form of a reported value: timestamps in UTC ISO, everything else stripped and
    case-folded (two sources formatting the same expiry differently are not in conflict)."""
    stripped = text.strip()
    if len(stripped) >= _ISO_MIN_LENGTH and stripped[:4].isdigit() and stripped[4] == "-":
        try:
            parsed = datetime.fromisoformat(stripped.replace("Z", "+00:00"))
        except ValueError:
            return stripped.casefold()
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat()
    return stripped.casefold()


VALUE_TOKEN = "$value"  # noqa: S105 - a placeholder, not a credential; in `value_from`: fall back to the finding's normalized_value


def functional_value(finding: Finding, spec: FunctionalAttribute) -> str | None:
    """The value of `finding` for the functional attribute `spec` (None if it reports none).

    With an empty `value_from` the normalized value is compared; otherwise only the listed
    metadata keys (in order) count, and `$value` stands for the normalized value."""
    if not spec.value_from:
        return finding.normalized_value
    for key in spec.value_from:
        if key == VALUE_TOKEN:
            return finding.normalized_value
        reported = finding.metadata.get(key)
        if reported is not None and str(reported).strip():
            return str(reported).strip()
    return None


class CorrelationEngine:
    def __init__(self, cfg: EntityResolutionSection) -> None:
        self._cfg = cfg

    def correlate(
        self, findings: Sequence[Finding], resolution: ResolutionResult
    ) -> CorrelationResult:
        by_id = {f.id: f for f in findings}
        entities = {e.id: e for e in resolution.entities}
        relationships = [
            *self._stated_relationships(findings, resolution),
            *self._potential_relationships(by_id, entities, resolution),
        ]
        return CorrelationResult(
            relationships=sorted(relationships, key=lambda r: (r.type.value, str(r.id))),
            corroborations=self._corroborations(findings, resolution),
            conflicts=self._conflicts(findings, resolution),
        )

    # ---------------------------------------------------------------- stated relationships
    def _stated_relationships(
        self, findings: Sequence[Finding], resolution: ResolutionResult
    ) -> list[Relationship]:
        grouped: dict[tuple[UUID, UUID, RelationType], list[Finding]] = defaultdict(list)
        for finding in findings:
            hint = finding.relation_hint
            subject = resolution.finding_subject.get(finding.id)
            obj = resolution.finding_entity.get(finding.id)
            if hint is None or subject is None or obj is None or subject == obj:
                continue
            grouped[(subject, obj, hint.relation)].append(finding)
        result: list[Relationship] = []
        for (subject, obj, relation), stating in grouped.items():
            stating.sort(key=lambda f: (f.timestamp, str(f.id)))
            observed = any(f.provenance_kind is ProvenanceKind.OBSERVED for f in stating)
            collectors = sorted({f.collector for f in stating})
            result.append(
                Relationship(
                    id=relationship_id(stating[0].investigation_id, subject, obj, relation),
                    investigation_id=stating[0].investigation_id,
                    type=relation,
                    source_entity_id=subject,
                    target_entity_id=obj,
                    confidence=max(f.confidence for f in stating),
                    provenance_kind=(
                        ProvenanceKind.OBSERVED if observed else ProvenanceKind.DERIVED
                    ),
                    evidence=[
                        RelationshipEvidence(finding_id=f.id, role="hint", weight=f.confidence)
                        for f in stating
                    ],
                    created_by=f"{COLLECTOR_ACTOR_PREFIX}{collectors[0]}",
                    metadata={
                        "stated_by": [*collectors],
                        "sources": [*sorted({f.source for f in stating})],
                    },
                )
            )
        return result

    # ------------------------------------------------------------ potential relationships
    def _potential_relationships(
        self,
        by_id: dict[UUID, Finding],
        entities: dict[UUID, Entity],
        resolution: ResolutionResult,
    ) -> list[Relationship]:
        result: list[Relationship] = []
        for match in resolution.candidates:
            if match.score < self._cfg.link_threshold:
                continue  # stays a candidate: never promoted to a relationship here
            left, right = entities[match.left], entities[match.right]
            evidence = [
                *_side_evidence(left, "left", by_id),
                *_side_evidence(right, "right", by_id),
            ]
            if not evidence:
                continue  # nothing to explain the link with => no link
            result.append(
                Relationship(
                    id=relationship_id(
                        left.investigation_id, left.id, right.id, RelationType.POSSIBLY_SAME_AS
                    ),
                    investigation_id=left.investigation_id,
                    type=RelationType.POSSIBLY_SAME_AS,
                    source_entity_id=left.id,
                    target_entity_id=right.id,
                    confidence=match.score,
                    provenance_kind=ProvenanceKind.CORRELATED,
                    evidence=evidence,
                    created_by=CORRELATION_ACTOR,
                    metadata={
                        MATCH_SCORE_KEY: match.explanation(),
                        "inference": True,
                        "link_threshold": self._cfg.link_threshold,
                    },
                )
            )
        return result

    # ---------------------------------------------------------------------- corroboration
    def _corroborations(
        self, findings: Sequence[Finding], resolution: ResolutionResult
    ) -> dict[UUID, list[UUID]]:
        groups: dict[tuple[UUID, str, str], list[Finding]] = defaultdict(list)
        for finding in findings:
            own = resolution.finding_entity.get(finding.id)
            if own is not None:
                groups[(own, "entity", canonical_value(finding.normalized_value))].append(finding)
                continue
            subject = resolution.finding_subject.get(finding.id)
            if subject is not None:
                value = self._attribute_value(finding)
                groups[(subject, finding.type.value, canonical_value(value))].append(finding)
        corroborated: dict[UUID, list[UUID]] = {}
        for members in groups.values():
            if len({f.source for f in members}) < 2:
                continue
            for finding in members:
                others = sorted((f.id for f in members if f.source != finding.source), key=str)
                corroborated[finding.id] = others
        return dict(sorted(corroborated.items(), key=lambda item: str(item[0])))

    def _attribute_value(self, finding: Finding) -> str:
        for spec in self._cfg.functional_attributes:
            if spec.finding_type is finding.type and spec.scope == "subject":
                value = functional_value(finding, spec)
                if value is not None:
                    return value
        return finding.normalized_value

    # --------------------------------------------------------------------------- conflicts
    def _conflicts(
        self, findings: Sequence[Finding], resolution: ResolutionResult
    ) -> list[Conflict]:
        conflicts: list[Conflict] = []
        for spec in self._cfg.functional_attributes:
            grouped: dict[tuple[UUID, str], list[tuple[str, Finding]]] = defaultdict(list)
            for finding in findings:
                if finding.type is not spec.finding_type:
                    continue
                owner = (
                    resolution.finding_entity.get(finding.id)
                    if spec.scope == "self"
                    else resolution.finding_subject.get(finding.id)
                )
                value = functional_value(finding, spec)
                if owner is None or value is None:
                    continue
                within = ""
                if spec.compare_within is not None:
                    within = str(finding.metadata.get(spec.compare_within, ""))
                grouped[(owner, within)].append((value, finding))
            for (owner, within), reported in grouped.items():
                conflict = _build_conflict(spec, owner, within, reported)
                if conflict is not None:
                    conflicts.append(conflict)
        return sorted(conflicts, key=lambda c: (c.attribute, str(c.entity_id)))


def _side_evidence(
    entity: Entity, role: str, by_id: dict[UUID, Finding]
) -> list[RelationshipEvidence]:
    ids = list(entity.finding_ids)
    if not ids:  # implied entity: its only trace is the findings that named it
        ids = [fid for values in entity.attributes.values() for fid in values]
    return [
        RelationshipEvidence(finding_id=fid, role=role, weight=by_id[fid].confidence)
        for fid in dict.fromkeys(ids)
        if fid in by_id
    ]


def _build_conflict(
    spec: FunctionalAttribute, owner: UUID, within: str, reported: list[tuple[str, Finding]]
) -> Conflict | None:
    values: dict[str, list[UUID]] = {}
    shown: dict[str, str] = {}
    sources: set[str] = set()
    for value, finding in sorted(reported, key=lambda r: (r[1].timestamp, str(r[1].id))):
        key = canonical_value(value)
        shown.setdefault(key, value)
        values.setdefault(key, []).append(finding.id)
        sources.add(finding.source)
    if len(values) < 2 or len(sources) < 2:
        return None
    attribute = f"{spec.name}:{within}" if within else spec.name
    investigation_id = reported[0][1].investigation_id
    return Conflict(
        id=conflict_id(investigation_id, owner, attribute),
        investigation_id=investigation_id,
        entity_id=owner,
        attribute=attribute[:64],
        values={shown[key]: ids for key, ids in values.items()},
    )
