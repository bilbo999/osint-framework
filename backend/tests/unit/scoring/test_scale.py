"""scale_version (ADR-029 (10)): what changes the scale and what never does."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from app.core.config import ScoringConfig, load_config
from app.core.settings import REPO_ROOT
from app.domain import FindingType
from app.scoring.exposure import FORMULA_VERSION
from app.scoring.scale import canonical_scoring_params, scale_version
from tests.unit.scoring.builders import golden_config

ACTIVE = {
    "dns_records": frozenset({FindingType.SUBDOMAIN, FindingType.IP_ADDRESS}),
    "hibp_breaches": frozenset({FindingType.BREACH_EXPOSURE}),
}


def version_of(
    cfg: ScoringConfig,
    active: dict[str, frozenset[FindingType]] | None = None,
    *,
    correlation: bool = True,
    extra: tuple[str, ...] = (),
    formula: int = FORMULA_VERSION,
) -> str:
    return scale_version(
        canonical_scoring_params(cfg),
        ACTIVE if active is None else active,
        correlation,
        extra,
        formula,
    )


def edited(cfg: ScoringConfig, change: Callable[[dict], None]) -> ScoringConfig:  # type: ignore[type-arg]
    raw = cfg.model_dump(mode="json")
    change(raw)
    return ScoringConfig.model_validate(raw)


@pytest.fixture
def cfg() -> ScoringConfig:
    return golden_config()


def test_it_is_a_sha256_hex_digest(cfg: ScoringConfig) -> None:
    version = version_of(cfg)
    assert len(version) == 64
    assert int(version, 16) >= 0


# ------------------------------------------------------------------------- does NOT change
def test_comments_spacing_and_key_order_of_the_yaml_do_not_change_it(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    shutil.copytree(REPO_ROOT / "config", config_dir)
    before = load_config(config_dir)
    path = config_dir / "scoring.yaml"
    text = path.read_text("utf-8")
    # a new comment, extra blank lines and the severity section moved to the top
    head, sep, rest = text.partition("\nseverity:")
    assert sep
    path.write_text(
        "# a comment that changes the bytes\n\nseverity:"
        + rest
        + "\n\n"
        + head.replace("version: 1", "version: 1   # same").replace(
            "[email], points: 4,", "[email], points: 4.0,"  # 1 vs 1.0
        )
        + "\n",
        "utf-8",
    )
    assert "[email], points: 4.0," in path.read_text("utf-8")
    after = load_config(config_dir)

    assert after.scoring_hash != before.scoring_hash  # the bytes changed ...
    assert version_of(after.scoring) == version_of(before.scoring)  # ... the scale did not


def test_an_integer_written_as_a_float_is_the_same_number(cfg: ScoringConfig) -> None:
    def as_int(raw: dict) -> None:  # type: ignore[type-arg]
        raw["exposure"]["total_max"] = 100  # was 100.0 after validation
        raw["exposure"]["categories"]["social"]["rules"][0]["points"] = 3

    def as_float(raw: dict) -> None:  # type: ignore[type-arg]
        raw["exposure"]["total_max"] = 100.0
        raw["exposure"]["categories"]["social"]["rules"][0]["points"] = 3.0

    assert version_of(edited(cfg, as_int)) == version_of(edited(cfg, as_float))


def test_texts_and_the_severity_section_are_left_out(cfg: ScoringConfig) -> None:
    def texts(raw: dict) -> None:  # type: ignore[type-arg]
        social = raw["exposure"]["categories"]["social"]
        social["label"] = "Another label"
        social["description"] = "Another description"
        social["rules"][0]["explanation"] = "Another explanation"

    def severity(raw: dict) -> None:  # type: ignore[type-arg]
        raw["severity"]["default"] = "high"
        raw["severity"]["by_finding_type"] = {}

    base = version_of(cfg)
    assert version_of(edited(cfg, texts)) == base
    assert version_of(edited(cfg, severity)) == base


def test_the_order_of_collectors_types_and_extra_rules_does_not_matter(cfg: ScoringConfig) -> None:
    reordered = {
        "hibp_breaches": frozenset({FindingType.BREACH_EXPOSURE}),
        "dns_records": frozenset({FindingType.IP_ADDRESS, FindingType.SUBDOMAIN}),
    }
    assert version_of(cfg, reordered, extra=("b.x", "a.y")) == version_of(cfg, extra=("a.y", "b.x"))


# ------------------------------------------------------------------------------ DOES change
def test_a_weight_changes_it(cfg: ScoringConfig) -> None:
    def weight(raw: dict) -> None:  # type: ignore[type-arg]
        raw["exposure"]["categories"]["social"]["rules"][0]["points"] = 4

    def confidence(raw: dict) -> None:  # type: ignore[type-arg]
        raw["confidence"]["source_reliability"]["dns"] = 0.5

    base = version_of(cfg)
    assert version_of(edited(cfg, weight)) != base
    assert version_of(edited(cfg, confidence)) != base  # confidence shapes the number too


def test_the_active_collectors_and_their_types_change_it(cfg: ScoringConfig) -> None:
    base = version_of(cfg)
    assert version_of(cfg, {"dns_records": ACTIVE["dns_records"]}) != base  # one fewer
    assert version_of(cfg, {**ACTIVE, "crtsh": frozenset({FindingType.SUBDOMAIN})}) != base
    assert (
        version_of(cfg, {**ACTIVE, "dns_records": frozenset({FindingType.SUBDOMAIN})}) != base
    )  # one type fewer


def test_the_correlation_the_union_and_the_formula_change_it(cfg: ScoringConfig) -> None:
    base = version_of(cfg)
    assert version_of(cfg, correlation=False) != base
    assert version_of(cfg, extra=("contact.email",)) != base
    assert version_of(cfg, formula=FORMULA_VERSION + 1) != base


def test_canonical_params_have_floats_and_no_texts(cfg: ScoringConfig) -> None:
    params = canonical_scoring_params(cfg)
    assert isinstance(params, dict)
    assert "severity" not in params

    def walk(value: object) -> None:
        if isinstance(value, dict):
            assert not {"label", "description", "explanation"} & value.keys()
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
        else:
            assert not isinstance(value, int) or isinstance(value, bool)

    walk(params)
    exposure = params["exposure"]
    assert isinstance(exposure, dict)
    assert exposure["total_max"] == 100.0
