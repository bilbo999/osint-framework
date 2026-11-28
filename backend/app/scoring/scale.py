"""Version of the Exposure scale (ADR-029 (10)). Pure: no I/O, no clock.

`scale_version` identifies everything that decides what a normalized score means: the formula
(`FORMULA_VERSION`), the scoring parameters, the collectors that succeeded (with what they can
discover), whether the correlation ran and the rules that only count through the union rule. Two
scores are comparable only when they share it.

It is NOT the hash of scoring.yaml's bytes (`scoring_hash`, kept apart): the parameters are hashed
AFTER validation, as canonical JSON, so comments, spacing, key order or writing `1` for `1.0` do not
change it. Texts and what never reaches the number (`label`, `description`, `explanation` and the
`severity` section) are left out.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping

from pydantic import JsonValue

from app.core.config import ExposureConfig, ScoringConfig
from app.domain.enums import FindingType

#: Keys whose values are text for people, never an input of the number.
TEXT_KEYS = frozenset({"label", "description", "explanation"})
#: Top-level sections of scoring.yaml that do not affect the Exposure Score.
EXCLUDED_SECTIONS = frozenset({"severity"})


def _canonical(value: JsonValue) -> JsonValue:
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, list):
        return [_canonical(item) for item in value]
    return {key: _canonical(item) for key, item in value.items() if key not in TEXT_KEYS}


def canonical_scoring_params(cfg: ScoringConfig) -> JsonValue:
    """The validated scoring parameters that shape the number, with every number as a float."""
    dumped: dict[str, JsonValue] = cfg.model_dump(mode="json")
    return _canonical({k: v for k, v in dumped.items() if k not in EXCLUDED_SECTIONS})


def canonical_exposure_params(cfg: ExposureConfig) -> JsonValue:
    """Same canonical form for a calculator built from the exposure section alone (tests)."""
    return _canonical({"exposure": cfg.model_dump(mode="json")})


def sorted_types(types: Iterable[FindingType]) -> list[FindingType]:
    return sorted(types, key=lambda t: t.value)


def scale_version(
    params: JsonValue,
    active: Mapping[str, Iterable[FindingType]],
    correlation_active: bool,
    extra_rules: Iterable[str],
    formula_version: int,
) -> str:
    """sha256 (hex) of the canonical JSON of everything the scale depends on."""
    collectors: dict[str, JsonValue] = {
        name: [t.value for t in sorted_types(types)] for name, types in active.items()
    }
    extra: list[JsonValue] = [*sorted(set(extra_rules))]
    payload: JsonValue = {
        "formula_version": formula_version,
        "params": params,
        "active_collectors": collectors,
        "correlation_active": correlation_active,
        "extra_attainable_rules": extra,
    }
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
