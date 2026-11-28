"""What an investigation COULD score (ADR-029 (5), (6)). Pure: no I/O, no clock.

A finding rule is attainable when a collector that succeeded can DISCOVER one of its types (and, if
the rule names `collectors:`, it is one of them); a relationship rule when the correlation ran.
Union: a rule something actually scored in is attainable too, so no category can ever exceed what
it could reach and the normalized total never goes over 100.

    rule_max            = points x max_occurrences
    category attainable = min(max_points, Σ rule_max of its attainable rules)
    attainable_max      = Σ category attainable
    coverage            = attainable_max / total_max

Everything is exact (`Fraction(str(x))` from the validated config values) and compared for exact
equality: COMPLETE when attainable == max_points, NOT_EVALUATED when it is 0, PARTIAL otherwise.
Floats only appear when the result is stored. `metadata_equals` does not narrow the reach: it is
the best case (the collector *can* produce the data).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from fractions import Fraction

from app.core.config import ExposureConfig, ExposureRule
from app.domain.enums import CoverageStatus, FindingType


@dataclass(frozen=True, slots=True)
class Capabilities:
    """What could be measured in one investigation (ADR-029 (4))."""

    #: Collectors with at least one SUCCESS run -> the types they can discover.
    active: Mapping[str, frozenset[FindingType]]
    #: The correlation finished at least once in the investigation.
    correlation_active: bool


def exact(value: float) -> Fraction:
    """A config number as the decimal it was written as (0.1 is 1/10, not its binary float)."""
    return Fraction(str(value))


@dataclass(frozen=True, slots=True)
class RuleReach:
    rule_id: str
    attainable: bool
    rule_max: Fraction
    #: Attainable only because something scored in it (no active collector could reach it).
    via_union: bool = False


@dataclass(frozen=True, slots=True)
class CategoryReach:
    name: str
    max_points: Fraction
    attainable: Fraction
    status: CoverageStatus
    rules: tuple[RuleReach, ...]

    @property
    def coverage(self) -> Fraction:
        return self.attainable / self.max_points


@dataclass(frozen=True, slots=True)
class AttainableResult:
    categories: Mapping[str, CategoryReach]
    total: Fraction
    total_max: Fraction
    #: Sorted ids of the rules that are attainable only through the union rule.
    extra_rules: tuple[str, ...]

    @property
    def coverage(self) -> Fraction:
        return self.total / self.total_max


def rule_attainable(rule: ExposureRule, caps: Capabilities) -> bool:
    """Whether the capabilities alone (without the union rule) can reach `rule`."""
    if rule.kind == "relationship":
        return caps.correlation_active
    wanted = set(rule.finding_types)
    allowed = set(rule.collectors)
    return any(
        (not allowed or name in allowed) and not wanted.isdisjoint(types)
        for name, types in caps.active.items()
    )


def _status(attainable: Fraction, max_points: Fraction) -> CoverageStatus:
    if attainable == 0:
        return CoverageStatus.NOT_EVALUATED
    if attainable == max_points:
        return CoverageStatus.COMPLETE
    return CoverageStatus.PARTIAL


def attainable(
    cfg: ExposureConfig, caps: Capabilities, scored_rule_ids: Collection[str]
) -> AttainableResult:
    categories: dict[str, CategoryReach] = {}
    extra: list[str] = []
    for name, category in cfg.categories.items():
        rules: list[RuleReach] = []
        for rule in category.rules:
            by_caps = rule_attainable(rule, caps)
            via_union = not by_caps and rule.id in scored_rule_ids
            if via_union:
                extra.append(rule.id)
            rules.append(
                RuleReach(
                    rule_id=rule.id,
                    attainable=by_caps or via_union,
                    rule_max=exact(rule.points) * rule.max_occurrences,
                    via_union=via_union,
                )
            )
        max_points = exact(category.max_points)
        reach = min(max_points, sum((r.rule_max for r in rules if r.attainable), Fraction(0)))
        categories[name] = CategoryReach(
            name=name,
            max_points=max_points,
            attainable=reach,
            status=_status(reach, max_points),
            rules=tuple(rules),
        )
    return AttainableResult(
        categories=categories,
        total=sum((c.attainable for c in categories.values()), Fraction(0)),
        total_max=exact(cfg.total_max),
        extra_rules=tuple(sorted(extra)),
    )
