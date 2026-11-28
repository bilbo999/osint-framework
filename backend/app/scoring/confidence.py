"""Confidence of findings and relationships (ADR-007, docs/architecture.md A.2).

    confidence = min(provenance_cap[kind], Σ weight_i · factor_i)        factor_i in [0, 1]

`ConfidenceCalculator` is pure (clock injected); every weight, cap and table comes from
config/scoring.yaml. `ConfidenceService` loads the investigation, recomputes the confidence of
every finding, relationship and entity, and stores the breakdown for the "why this confidence"
tooltip. The value a collector set (`provisional_confidence`) is always overwritten.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

import structlog
from pydantic import JsonValue

from app.core.config import ConfidenceConfig, ScoringConfig
from app.db.uow import UnitOfWork
from app.domain.entity import MATCH_SCORE_KEY
from app.domain.enums import FindingType, InvestigationStatus, ProvenanceKind, RelationType
from app.domain.errors import InvestigationClosedError, InvestigationNotFoundError
from app.domain.evidence import EvidenceKind
from app.domain.finding import Finding
from app.domain.records import AuditEvent, Relationship
from app.domain.score import ConfidenceBreakdown, FindingScoring
from app.repositories.outbox import entity_upsert_event, relationship_upsert_event
from app.scoring.severity import severity_for

log = structlog.get_logger(__name__)

CONFIDENCE_RUN_ACTION = "confidence.run"
#: Key of the relationship metadata that carries the stored `ConfidenceBreakdown`.
CONFIDENCE_FACTORS_KEY = "confidence_factors"
#: Key under which tables look up the fallback value.
DEFAULT_KEY = "default"
NO_EVIDENCE_KEY = "none"
#: Decimals kept when persisting a confidence value (presentation precision, not a weight).
VALUE_DECIMALS = 4

SECONDS_PER_DAY = 86_400.0
FACT_KINDS = frozenset({ProvenanceKind.OBSERVED, ProvenanceKind.DERIVED})


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _unit(value: float) -> float:
    return min(1.0, max(0.0, value))


def _mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values)


class ConfidenceCalculator:
    def __init__(self, cfg: ConfidenceConfig, now: Callable[[], datetime] = _utc_now) -> None:
        self._cfg = cfg
        self._now = now

    # ------------------------------------------------------------------------ factors
    def source_reliability(self, source: str) -> float:
        table = self._cfg.source_reliability
        return table.get(source, table[DEFAULT_KEY])

    def evidence_quality(self, kind: EvidenceKind | None) -> float:
        table = self._cfg.evidence_quality
        if kind is None:
            return table[NO_EVIDENCE_KEY] if NO_EVIDENCE_KEY in table else table[DEFAULT_KEY]
        return table.get(kind.value, table[DEFAULT_KEY])

    def corroboration(self, independent_sources: int) -> float:
        saturation = self._cfg.corroboration.saturation_sources
        return _unit(max(0, independent_sources) / saturation)

    def freshness(self, finding_type: FindingType, observed_at: datetime) -> float:
        """Half-life decay 2^(-age/half_life): exactly one half when the age equals the half-life.
        A timestamp in the future counts as age 0."""
        freshness = self._cfg.freshness
        half_life = freshness.half_life_days.get(finding_type, freshness.default_half_life_days)
        age_days = max(0.0, (self._now() - observed_at).total_seconds() / SECONDS_PER_DAY)
        return math.exp2(-age_days / half_life)  # same as (1/2) ** (age / half_life)

    # ----------------------------------------------------------------------- combination
    def _combine(self, factors: dict[str, float], kind: ProvenanceKind) -> ConfidenceBreakdown:
        weights: dict[str, float] = {str(name): w for name, w in self._cfg.weights.items()}
        raw = math.fsum(weights[name] * factors[name] for name in weights)
        cap = self._cfg.provenance_caps[kind]
        return ConfidenceBreakdown(
            factors=factors,
            weights=weights,
            raw=raw,
            cap=cap,
            value=round(_unit(min(cap, raw)), VALUE_DECIMALS),
        )

    def for_finding(
        self,
        finding: Finding,
        evidence_kind: EvidenceKind | None,
        independent_sources: int,
        entity_match: float = 1.0,
    ) -> ConfidenceBreakdown:
        """`independent_sources` counts distinct `Finding.source`s reporting the same thing
        (the finding's own included). `entity_match` only matters for CORRELATED/INFERRED
        findings: facts (OBSERVED/DERIVED) always match their entity."""
        match = 1.0 if finding.provenance_kind in FACT_KINDS else _unit(entity_match)
        factors = {
            "source_reliability": self.source_reliability(finding.source),
            "evidence_quality": self.evidence_quality(evidence_kind),
            "entity_match": match,
            "corroboration": self.corroboration(independent_sources),
            "freshness": self.freshness(finding.type, finding.timestamp),
        }
        return self._combine(factors, finding.provenance_kind)

    def for_relationship(
        self,
        rel: Relationship,
        evidence: Sequence[Finding],
        evidence_kinds: Mapping[UUID, EvidenceKind | None] | None = None,
    ) -> ConfidenceBreakdown:
        """Same five factors, aggregated over the findings that support the relationship:
        source reliability, evidence quality and freshness are the mean over them,
        corroboration counts their distinct (non-seed) sources, and entity_match is the entity
        resolution score for CORRELATED/INFERRED relations (1.0 for stated ones).
        With no supporting findings there is no basis: only the table defaults remain."""
        kinds = evidence_kinds or {}
        if evidence:
            reliability = _mean([self.source_reliability(f.source) for f in evidence])
            quality = _mean([self.evidence_quality(kinds.get(f.id)) for f in evidence])
            freshness = _mean([self.freshness(f.type, f.timestamp) for f in evidence])
            sources = len({f.source for f in evidence if not f.is_user_seed})
        else:
            reliability = self._cfg.source_reliability[DEFAULT_KEY]
            quality = self.evidence_quality(None)
            freshness = 0.0
            sources = 0
        factors = {
            "source_reliability": reliability,
            "evidence_quality": quality,
            "entity_match": self._relationship_match(rel),
            "corroboration": self.corroboration(sources),
            "freshness": freshness,
        }
        return self._combine(factors, rel.provenance_kind)

    @staticmethod
    def _relationship_match(rel: Relationship) -> float:
        if rel.provenance_kind in FACT_KINDS:
            return 1.0
        score = rel.metadata.get(MATCH_SCORE_KEY)
        value = score.get("score") if isinstance(score, dict) else None
        if isinstance(value, int | float) and not isinstance(value, bool):
            return _unit(float(value))
        return 0.0  # an inference without its entity-resolution score earns no match credit


# ====================================================================================== service
@dataclass(frozen=True, slots=True)
class ConfidenceSummary:
    findings: int
    relationships: int
    entities: int


class ConfidenceRunner(Protocol):
    """What the orchestrator needs from the confidence step."""

    async def run(
        self, investigation_id: UUID, reference_at: datetime | None = None
    ) -> ConfidenceSummary: ...


class ConfidenceService:
    """Recompute and store every confidence of an investigation. Run it AFTER the correlation
    (it reads the corroborations and relationships stored there) and BEFORE the exposure."""

    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        cfg: ScoringConfig,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._uow_factory = uow_factory
        self._cfg = cfg
        self._clock = clock

    async def run(
        self, investigation_id: UUID, reference_at: datetime | None = None
    ) -> ConfidenceSummary:
        """`reference_at`: the instant freshness is measured at, shared with the Exposure Score
        (ADR-029 (8)). None = this service's clock."""
        now = reference_at or self._clock()
        calculator = ConfidenceCalculator(self._cfg.confidence, lambda: now)  # one instant
        async with self._uow_factory() as uow:
            investigation = await uow.investigations.get(investigation_id)
            if investigation is None:
                raise InvestigationNotFoundError(investigation_id)
            if investigation.status is InvestigationStatus.CLOSED:
                raise InvestigationClosedError(investigation_id)

            findings = await uow.findings.list_all(investigation_id)
            relationships = await uow.relationships.list_all(investigation_id)
            entities = await uow.entities.list_all(investigation_id)
            by_id = {f.id: f for f in findings}
            kinds = await uow.evidence.kinds_by_ids(
                {f.evidence_id for f in findings if f.evidence_id is not None}
            )

            # --- findings
            others: dict[str, list[UUID]] = defaultdict(list)
            for entity in entities:
                for finding_key, corroborating in entity.corroborated_by.items():
                    others[finding_key].extend(corroborating)
            match_scores = _best_match_scores(relationships)
            scorings: list[FindingScoring] = []
            confidence_of: dict[UUID, float] = {}
            for finding in findings:
                breakdown = calculator.for_finding(
                    finding,
                    kinds.get(finding.evidence_id) if finding.evidence_id else None,
                    self._independent_sources(finding, others.get(str(finding.id), []), by_id),
                    match_scores.get(finding.id, 1.0),
                )
                confidence_of[finding.id] = breakdown.value
                scorings.append(
                    FindingScoring(
                        finding_id=finding.id,
                        confidence=breakdown.value,
                        breakdown=breakdown,
                        severity=severity_for(finding, self._cfg.severity),
                    )
                )
            await uow.findings.update_scoring(scorings)

            # --- relationships
            changed_relationships = 0
            for rel in relationships:
                supporting = [by_id[fid] for fid in rel.finding_ids if fid in by_id]
                breakdown = calculator.for_relationship(
                    rel,
                    supporting,
                    {f.id: kinds.get(f.evidence_id) for f in supporting if f.evidence_id},
                )
                factors: JsonValue = breakdown.model_dump(mode="json")
                updated = rel.model_copy(
                    update={
                        "confidence": breakdown.value,
                        "metadata": {**rel.metadata, CONFIDENCE_FACTORS_KEY: factors},
                        # The correlation weighs each piece of evidence with its finding's
                        # confidence: keep them in step so the next correlation finds them equal.
                        "evidence": [
                            e.model_copy(
                                update={"weight": confidence_of.get(e.finding_id, e.weight)}
                            )
                            for e in rel.evidence
                        ],
                    }
                )
                if updated != rel:
                    await uow.relationships.update(updated)
                    await uow.outbox.add(relationship_upsert_event(updated, now))
                    changed_relationships += 1

            # --- entities: the strongest confidence among the findings that describe them
            changed_entities = 0
            for entity in entities:
                related = [
                    *entity.finding_ids,
                    *(
                        UUID(fid)
                        for ids in entity.attributes.values()
                        if isinstance(ids, list)
                        for fid in ids
                        if isinstance(fid, str)
                    ),
                ]
                values = [confidence_of[fid] for fid in related if fid in confidence_of]
                if not values or max(values) == entity.confidence:
                    continue
                refreshed = entity.model_copy(update={"confidence": max(values), "updated_at": now})
                await uow.entities.update(refreshed)
                await uow.outbox.add(entity_upsert_event(refreshed, now))
                changed_entities += 1

            summary = ConfidenceSummary(len(findings), len(relationships), len(entities))
            await uow.audit.add(
                AuditEvent(
                    investigation_id=investigation_id,
                    action=CONFIDENCE_RUN_ACTION,
                    entity_type="investigation",
                    entity_id=investigation_id,
                    details={
                        "findings": summary.findings,
                        "relationships": summary.relationships,
                        "entities": summary.entities,
                        "relationships_changed": changed_relationships,
                        "entities_changed": changed_entities,
                        "scoring_version": self._cfg.version,
                    },
                    created_at=now,
                )
            )
            await uow.commit()
        log.info(
            "confidence_finished",
            findings=summary.findings,
            relationships=summary.relationships,
            entities=summary.entities,
        )
        return summary

    @staticmethod
    def _independent_sources(
        finding: Finding, corroborating: Sequence[UUID], by_id: Mapping[UUID, Finding]
    ) -> int:
        """Distinct sources reporting the same thing, the finding's own included. What the user
        typed (user_seed) is never an independent source."""
        sources = {finding.source}
        for other_id in corroborating:
            other = by_id.get(other_id)
            if other is not None and not other.is_user_seed:
                sources.add(other.source)
        return len(sources)


def _best_match_scores(relationships: Sequence[Relationship]) -> dict[UUID, float]:
    """Entity-resolution score per finding, from the POSSIBLY_SAME_AS relations it supports."""
    best: dict[UUID, float] = {}
    for rel in relationships:
        if rel.type is not RelationType.POSSIBLY_SAME_AS:
            continue
        score = rel.metadata.get(MATCH_SCORE_KEY)
        value = score.get("score") if isinstance(score, dict) else None
        if isinstance(value, int | float) and not isinstance(value, bool):
            for finding_id in rel.finding_ids:
                best[finding_id] = max(best.get(finding_id, 0.0), float(value))
    return best
