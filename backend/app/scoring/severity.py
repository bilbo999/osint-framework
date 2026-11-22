"""Severity of a finding for the findings table (config/scoring.yaml -> severity)."""

from __future__ import annotations

from app.core.config import SeverityConfig
from app.domain.enums import Severity
from app.domain.finding import Finding


def severity_for(finding: Finding, cfg: SeverityConfig) -> Severity:
    """Mapping by finding type, `cfg.default` for any type not listed. It depends on what the
    finding *is*, never on its confidence (those are separate concepts)."""
    return cfg.by_finding_type.get(finding.type, cfg.default)
