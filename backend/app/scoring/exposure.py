"""Exposure Score 0-100 with seven explainable categories (ADR-008, docs/architecture.md A.3).

    contribution   = rule.points * confidence * provenance_multiplier
    rule result    = its `max_occurrences` best contributions, ONE per exposure (see below)
    category score = min(max_points, Σ rule results)
    total          = Σ category scores                      (raw: keeps its Phase 7 meaning)
    normalized     = total / attainable_max * 100            (ADR-029, see app.scoring.attainable)

The normalized score is what is presented: it is measured against what the collectors that
succeeded in THIS investigation could reach, and always comes with its coverage and its
`scale_version`. A category nothing could reach is "not evaluated" (normalized None), never 0; with
nothing attainable at all there is no score.

`ExposureCalculator` is pure and takes everything from config/scoring.yaml; the output lists every
contribution (finding or relationship) so the UI can show exactly what makes up each number.
Findings that only restate the user's own seeds (`metadata.origin == "user_seed"`) never score.

"Same exposure" (ADR-024): within a rule, findings of the same type and normalized value about the
same subject are ONE exposure however many collectors or runs reported it, so re-scanning never
changes the score. The subject is the finding's `relation_hint` when the source stated one (a
subdomain or IP is the same fact whoever asked) and otherwise the target it was found for (the same
breach on two different email targets is two exposures). The best contribution represents it.
Rounding is left to presentation: nothing here is rounded, so Σ contributions == raw_points.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

import structlog
from pydantic import JsonValue, ValidationError

from app.core.config import ExposureCategory, ExposureConfig, ExposureRule, ScoringConfig
from app.db.uow import UnitOfWork
from app.domain.enums import FindingType, InvestigationStatus
from app.domain.errors import InvestigationClosedError, InvestigationNotFoundError
from app.domain.finding import Finding
from app.domain.records import CORRELATION_RUN_ACTION, AuditEvent, Relationship
from app.domain.score import (
    CategoryScore,
    ConfidenceBreakdown,
    Contribution,
    ContributionSnapshot,
    ExposureScore,
    RuleCoverage,
    ScaleBasis,
)
from app.scoring.attainable import AttainableResult, Capabilities, attainable
from app.scoring.confidence import CONFIDENCE_FACTORS_KEY
from app.scoring.scale import (
    canonical_exposure_params,
    canonical_scoring_params,
    scale_version,
    sorted_types,
)

log = structlog.get_logger(__name__)

EXPOSURE_RUN_ACTION = "exposure.run"
#: Version of the scoring CODE (not a weight): 1 = raw Phase 7 formula, 2 = normalized by the
#: attainable maximum (ADR-029). Part of every scale_version.
FORMULA_VERSION = 2

__all__ = [
    "EXPOSURE_RUN_ACTION",
    "FORMULA_VERSION",
    "Capabilities",
    "ExposureCalculator",
    "ExposureRunner",
    "ExposureService",
    "json_equal",
    "metadata_matches",
]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def json_equal(actual: JsonValue | None, expected: JsonValue) -> bool:
    """Equality for `metadata_equals`: `True` never matches `1`, and nested values compare
    structurally."""
    if isinstance(actual, bool) or isinstance(expected, bool):
        return isinstance(actual, bool) and isinstance(expected, bool) and actual == expected
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            json_equal(actual[key], expected[key]) for key in expected
        )
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(
            json_equal(a, e) for a, e in zip(actual, expected, strict=True)
        )
    return actual == expected


def metadata_matches(metadata: Mapping[str, JsonValue], expected: Mapping[str, JsonValue]) -> bool:
    return all(
        key in metadata and json_equal(metadata[key], value) for key, value in expected.items()
    )


@dataclass(frozen=True, slots=True)
class _Candidate:
    contribution: Contribution
    confidence: float
    #: stable tie-breaker (string form of the finding/relationship id)
    key: str
    #: what makes two candidates "the same exposure" (compared inside one rule)
    exposure: tuple[object, ...]
    is_synthetic: bool = False


def _exposure_key(finding: Finding) -> tuple[object, ...]:
    """Identity of the exposure a finding reports (ADR-024)."""
    hint = finding.relation_hint
    subject = (hint.subject_type, hint.subject_value) if hint else finding.target_id
    return (finding.type, finding.normalized_value, subject)


def _subject_of(finding: Finding) -> str | None:
    """Readable form of the subject in `_exposure_key` (stored in the snapshot)."""
    hint = finding.relation_hint
    if hint is not None:
        return f"{hint.subject_type.value}:{hint.subject_value}"
    return f"target:{finding.target_id}" if finding.target_id else None


def _relationship_breakdown(rel: Relationship) -> ConfidenceBreakdown | None:
    raw = rel.metadata.get(CONFIDENCE_FACTORS_KEY)
    if not isinstance(raw, dict):
        return None
    try:
        return ConfidenceBreakdown.model_validate(raw)
    except ValidationError:
        return None  # written by an older version: the snapshot still keeps the confidence


def _distinct(ordered: Sequence[_Candidate]) -> list[_Candidate]:
    """Keep the first (best) candidate of each exposure; `ordered` is already best-first."""
    seen: set[tuple[object, ...]] = set()
    kept: list[_Candidate] = []
    for candidate in ordered:
        if candidate.exposure not in seen:
            seen.add(candidate.exposure)
            kept.append(candidate)
    return kept


class ExposureCalculator:
    """Pure Exposure Score calculation.

    `scale_params` are the canonical scoring parameters that enter `scale_version`
    (`canonical_scoring_params` of the whole ScoringConfig, as the service passes them). Built
    from an `ExposureConfig` alone (tests), only the exposure section is hashed."""

    def __init__(
        self,
        cfg: ExposureConfig,
        scoring_version: int = 1,
        *,
        scale_params: JsonValue | None = None,
    ) -> None:
        self._cfg = cfg
        self._version = scoring_version
        self._scale_params: JsonValue = (
            scale_params if scale_params is not None else canonical_exposure_params(cfg)
        )

    def compute(
        self,
        investigation_id: UUID,
        findings: Sequence[Finding],
        relationships: Sequence[Relationship],
        scoring_hash: str,
        now: datetime,
        *,
        capabilities: Capabilities,
        reference_at: datetime,
        breakdowns: Mapping[UUID, ConfidenceBreakdown] | None = None,
    ) -> ExposureScore | None:
        """The score, or None when nothing at all was attainable (ADR-029 (7)).

        1. contributions (as in Phase 7); 2. reach, with the union of the rules that scored;
        3. normalization; 4. a snapshot in every contribution (`breakdowns`: the stored
        confidence breakdown of each finding, when known)."""
        by_id = {f.id: f for f in findings}
        scorable = [f for f in findings if not f.is_user_seed]
        eligible_relationships = [r for r in relationships if not self._only_seeds(r, by_id)]
        synthetic_ids = frozenset(f.id for f in findings if f.is_synthetic)
        known = breakdowns or {}

        raw_categories: list[CategoryScore] = []
        used: dict[str, float] = {}  # id -> confidence, each finding/relationship counted once
        for name, category in self._cfg.categories.items():
            score, candidates = self._category(
                name, category, scorable, eligible_relationships, synthetic_ids, known
            )
            raw_categories.append(score)
            used.update({c.key: c.confidence for c in candidates})

        scored_rules = {c.rule_id for cat in raw_categories for c in cat.contributions}
        reach = attainable(self._cfg, capabilities, scored_rules)
        if reach.total == 0:
            return None
        attainable_max = float(reach.total)
        categories = [self._normalize(c, reach) for c in raw_categories]
        total = min(self._cfg.total_max, math.fsum(c.score for c in categories))
        # Only float rounding could take it over 100: every rule that scored is attainable.
        normalized_total = min(100.0, total / attainable_max * 100.0)
        active = {name: sorted_types(types) for name, types in sorted(capabilities.active.items())}
        return ExposureScore(
            investigation_id=investigation_id,
            total=total,
            total_max=self._cfg.total_max,
            categories=categories,
            scoring_hash=scoring_hash,
            scoring_version=self._version,
            computed_at=now,
            is_synthetic=any(f.is_synthetic for f in findings),
            confidence=math.fsum(used.values()) / len(used) if used else 0.0,
            normalized_total=normalized_total,
            attainable_max=attainable_max,
            coverage=float(reach.coverage),
            scale_version=scale_version(
                self._scale_params,
                active,
                capabilities.correlation_active,
                reach.extra_rules,
                FORMULA_VERSION,
            ),
            reference_at=reference_at,
            scale_basis=ScaleBasis(
                formula_version=FORMULA_VERSION,
                active_collectors=active,
                correlation_active=capabilities.correlation_active,
                extra_attainable_rules=list(reach.extra_rules),
            ),
        )

    @staticmethod
    def _normalize(category: CategoryScore, reach: AttainableResult) -> CategoryScore:
        r = reach.categories[category.name]
        reachable = float(r.attainable)
        return category.model_copy(
            update={
                "attainable_max": reachable,
                "coverage": float(r.coverage),
                "coverage_status": r.status,
                "normalized": min(1.0, category.score / reachable) if r.attainable else None,
                "rules": [
                    RuleCoverage(
                        rule_id=rule.rule_id,
                        attainable=rule.attainable,
                        rule_max=float(rule.rule_max),
                    )
                    for rule in r.rules
                ],
            }
        )

    @staticmethod
    def _only_seeds(rel: Relationship, by_id: Mapping[UUID, Finding]) -> bool:
        """A relationship supported exclusively by user-typed seeds is not discovered exposure."""
        supporting = [by_id[fid] for fid in rel.finding_ids if fid in by_id]
        return bool(supporting) and all(f.is_user_seed for f in supporting)

    # --------------------------------------------------------------------------- category
    def _category(
        self,
        name: str,
        category: ExposureCategory,
        findings: Sequence[Finding],
        relationships: Sequence[Relationship],
        synthetic_ids: frozenset[UUID],
        breakdowns: Mapping[UUID, ConfidenceBreakdown],
    ) -> tuple[CategoryScore, list[_Candidate]]:
        chosen: list[_Candidate] = []
        for rule in category.rules:
            candidates = (
                self._relationship_candidates(name, rule, relationships, synthetic_ids)
                if rule.kind == "relationship"
                else self._finding_candidates(name, rule, findings, breakdowns)
            )
            # Best first; the id breaks ties so the outcome never depends on input order.
            candidates.sort(key=lambda c: (-c.contribution.points, c.key))
            chosen.extend(_distinct(candidates)[: rule.max_occurrences])
        raw = math.fsum(c.contribution.points for c in chosen)
        return (
            CategoryScore(
                name=name,
                label=category.label,
                max_points=category.max_points,
                raw_points=raw,
                score=min(category.max_points, raw),
                capped=raw >= category.max_points,
                is_synthetic=any(c.is_synthetic for c in chosen),
                contributions=[c.contribution for c in chosen],
            ),
            chosen,
        )

    def _finding_candidates(
        self,
        category: str,
        rule: ExposureRule,
        findings: Sequence[Finding],
        breakdowns: Mapping[UUID, ConfidenceBreakdown],
    ) -> list[_Candidate]:
        wanted = set(rule.finding_types)
        collectors = set(rule.collectors)
        result: list[_Candidate] = []
        for finding in findings:
            if (
                finding.type not in wanted
                or (collectors and finding.collector not in collectors)
                or finding.confidence < self._cfg.min_confidence
                or not metadata_matches(finding.metadata, rule.metadata_equals)
            ):
                continue
            multiplier = self._cfg.provenance_multipliers[finding.provenance_kind]
            points = rule.points * finding.confidence * multiplier
            result.append(
                _Candidate(
                    Contribution(
                        category=category,
                        rule_id=rule.id,
                        finding_id=finding.id,
                        points=points,
                        provenance_kind=finding.provenance_kind,
                        explanation=self._explain(
                            rule,
                            f"{finding.type.value}: {finding.normalized_value}",
                            finding.confidence,
                            finding.provenance_kind.value,
                            multiplier,
                            points,
                        ),
                        snapshot=ContributionSnapshot(
                            confidence=finding.confidence,
                            breakdown=breakdowns.get(finding.id),
                            multiplier=multiplier,
                            subject_kind="finding",
                            subject_type=finding.type.value,
                            normalized_value=finding.normalized_value,
                            subject=_subject_of(finding),
                        ),
                    ),
                    finding.confidence,
                    str(finding.id),
                    _exposure_key(finding),
                    finding.is_synthetic,
                )
            )
        return result

    def _relationship_candidates(
        self,
        category: str,
        rule: ExposureRule,
        relationships: Sequence[Relationship],
        synthetic_ids: frozenset[UUID],
    ) -> list[_Candidate]:
        wanted = set(rule.relationship_types)
        result: list[_Candidate] = []
        for rel in relationships:
            if (
                rel.type not in wanted
                or rel.confidence < self._cfg.min_confidence
                or not metadata_matches(rel.metadata, rule.metadata_equals)
            ):
                continue
            multiplier = self._cfg.provenance_multipliers[rel.provenance_kind]
            points = rule.points * rel.confidence * multiplier
            result.append(
                _Candidate(
                    Contribution(
                        category=category,
                        rule_id=rule.id,
                        relationship_id=rel.id,
                        points=points,
                        provenance_kind=rel.provenance_kind,
                        explanation=self._explain(
                            rule,
                            f"{rel.type.value}: {rel.source_entity_id} -> {rel.target_entity_id}",
                            rel.confidence,
                            rel.provenance_kind.value,
                            multiplier,
                            points,
                        ),
                        snapshot=ContributionSnapshot(
                            confidence=rel.confidence,
                            breakdown=_relationship_breakdown(rel),
                            multiplier=multiplier,
                            subject_kind="relationship",
                            subject_type=rel.type.value,
                            subject=f"{rel.source_entity_id} -> {rel.target_entity_id}",
                        ),
                    ),
                    rel.confidence,
                    str(rel.id),
                    (rel.id,),
                    any(fid in synthetic_ids for fid in rel.finding_ids),
                )
            )
        return result

    @staticmethod
    def _explain(
        rule: ExposureRule,
        subject: str,
        confidence: float,
        provenance: str,
        multiplier: float,
        points: float,
    ) -> str:
        return (
            f"{rule.explanation} [{subject}] "
            f"{rule.points:g} points x confidence {confidence:g} x {provenance} {multiplier:g}"
            f" = {points:.4f}"
        )


# ====================================================================================== service
class ExposureRunner(Protocol):
    """What the orchestrator needs from the exposure step."""

    async def run(
        self, investigation_id: UUID, reference_at: datetime | None = None
    ) -> ExposureScore | None: ...


class ExposureService:
    """Compute and store a new Exposure Score. Run it AFTER the confidence step: the score is
    built from the stored confidences.

    `discoverable` maps every registered collector to the types it can discover (built-ins and
    plugins: `CollectorRegistry.discoverable_types()`). Together with the collector runs and the
    correlation audit trail of the investigation it says what could be measured (ADR-029 (4))."""

    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        cfg: ScoringConfig,
        scoring_hash: str,
        clock: Callable[[], datetime] = _utc_now,
        *,
        discoverable: Mapping[str, frozenset[FindingType]],
    ) -> None:
        self._uow_factory = uow_factory
        self._scoring_hash = scoring_hash
        self._clock = clock
        self._discoverable = dict(discoverable)
        self._calculator = ExposureCalculator(
            cfg.exposure, cfg.version, scale_params=canonical_scoring_params(cfg)
        )

    async def capabilities(self, uow: UnitOfWork, investigation_id: UUID) -> Capabilities:
        """Collectors with a SUCCESS run (any run, any target: findings add up across runs) and
        whether the correlation finished at least once. A collector that succeeded but is no
        longer registered brings no types (a warning; the union rule covers what it scored)."""
        succeeded = await uow.collector_runs.successful_collectors(investigation_id)
        if missing := sorted(succeeded - self._discoverable.keys()):
            log.warning("exposure_unregistered_collectors", collectors=missing)
        correlation = await uow.audit.latest_by_action(investigation_id, CORRELATION_RUN_ACTION)
        return Capabilities(
            active={
                name: self._discoverable[name] for name in succeeded if name in self._discoverable
            },
            correlation_active=correlation is not None,
        )

    async def run(
        self, investigation_id: UUID, reference_at: datetime | None = None
    ) -> ExposureScore | None:
        """A new score, or None when nothing could be measured (no score is stored then).
        `reference_at` is the instant the confidence step also used; None = the service clock."""
        now = self._clock()
        reference = reference_at or now
        async with self._uow_factory() as uow:
            investigation = await uow.investigations.get(investigation_id)
            if investigation is None:
                raise InvestigationNotFoundError(investigation_id)
            if investigation.status is InvestigationStatus.CLOSED:
                raise InvestigationClosedError(investigation_id)
            findings = await uow.findings.list_all(investigation_id)
            relationships = await uow.relationships.list_all(investigation_id)
            scorings = await uow.findings.list_scoring(investigation_id)
            score = self._calculator.compute(
                investigation_id,
                findings,
                relationships,
                self._scoring_hash,
                now,
                capabilities=await self.capabilities(uow, investigation_id),
                reference_at=reference,
                breakdowns={
                    fid: s.breakdown for fid, s in scorings.items() if s.breakdown is not None
                },
            )
            if score is None:
                log.info("exposure_not_attainable")
                return None
            await uow.scores.add_exposure(score)
            await uow.audit.add(
                AuditEvent(
                    investigation_id=investigation_id,
                    action=EXPOSURE_RUN_ACTION,
                    entity_type="score",
                    entity_id=score.id,
                    details={
                        "total": score.total,
                        "normalized_total": score.normalized_total,
                        "coverage": score.coverage,
                        "scale_version": score.scale_version,
                        "contributions": len(score.contributions),
                        "scoring_hash": score.scoring_hash,
                        "scoring_version": score.scoring_version,
                    },
                    created_at=now,
                )
            )
            await uow.commit()
        log.info(
            "exposure_finished",
            total=round(score.total, 2),
            normalized_total=round(score.normalized_total or 0.0, 2),
            coverage=round(score.coverage or 0.0, 4),
            contributions=len(score.contributions),
            scoring_hash=score.scoring_hash[:12],
        )
        return score
