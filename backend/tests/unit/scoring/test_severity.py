"""severity_for: mapping by finding type with a default."""

from __future__ import annotations

from uuid import uuid4

import pytest

from app.core.config import ScoringConfig
from app.domain import FindingType, Severity
from app.scoring.severity import severity_for
from tests.unit.scoring.builders import golden_config, make_finding


@pytest.fixture
def scoring() -> ScoringConfig:
    return golden_config()


@pytest.mark.parametrize(
    ("finding_type", "expected"),
    [
        (FindingType.BREACH_EXPOSURE, Severity.HIGH),
        (FindingType.EMAIL, Severity.MEDIUM),
        (FindingType.ACCOUNT_PRESENCE, Severity.LOW),
        (FindingType.SUBDOMAIN, Severity.INFO),  # not listed => default
        (FindingType.DOMAIN, Severity.INFO),
    ],
)
def test_mapping_by_type_and_default(
    scoring: ScoringConfig, finding_type: FindingType, expected: Severity
) -> None:
    finding = make_finding(uuid4(), finding_type, "x@example.com")
    assert severity_for(finding, scoring.severity) is expected


def test_severity_ignores_confidence(scoring: ScoringConfig) -> None:
    weak = make_finding(uuid4(), FindingType.BREACH_EXPOSURE, "b1", confidence=0.01)
    assert severity_for(weak, scoring.severity) is Severity.HIGH


def test_the_default_comes_from_the_config(scoring: ScoringConfig) -> None:
    custom = scoring.severity.model_copy(update={"default": Severity.LOW})
    assert severity_for(make_finding(uuid4(), FindingType.DOMAIN, "example.com"), custom) is (
        Severity.LOW
    )
