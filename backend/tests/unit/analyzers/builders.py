"""Finding factory for the analyzer tests: reserved example values only, evidence attached."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from app.domain import (
    EntityType,
    Finding,
    FindingType,
    ProvenanceKind,
    RelationHint,
    RelationType,
)
from tests.conftest import FIXED_NOW
from tests.fixtures.builders import make_evidence


def finding(
    investigation_id: UUID,
    finding_type: FindingType,
    value: str,
    *,
    source: str = "dns",
    collector: str | None = None,
    target_id: UUID | None = None,
    hint: tuple[EntityType, str, RelationType] | None = None,
    metadata: dict[str, Any] | None = None,
    derived_from: list[UUID] | None = None,
    synthetic: bool = False,
    confidence: float = 0.9,
    at: datetime | None = None,
    kind: ProvenanceKind = ProvenanceKind.OBSERVED,
    shared_evidence: Any = None,
) -> Finding:
    """One finding with its own evidence (or `shared_evidence`). `value` is also the
    normalized value: pass already-normalized values."""
    collector = collector or source
    evidence = shared_evidence or make_evidence(
        investigation_id,
        source=source,
        collector=collector,
        content=f'{{"{finding_type.value}": "{value}", "n": "{uuid4()}"}}',
        is_synthetic=synthetic,
    )
    data: dict[str, Any] = {
        "type": finding_type,
        "value": value,
        "normalized_value": value,
        "raw_value": value,
        "source": source,
        "timestamp": at or FIXED_NOW,
        "confidence": confidence,
        "collector": collector,
        "investigation_id": investigation_id,
        "target_id": target_id,
        "provenance_kind": kind,
        "is_synthetic": synthetic,
        "metadata": metadata or {},
        "relation_hint": (
            RelationHint(subject_type=hint[0], subject_value=hint[1], relation=hint[2])
            if hint
            else None
        ),
    }
    if kind is ProvenanceKind.OBSERVED:
        data["evidence"] = evidence
    if derived_from:
        data["derived_from"] = derived_from
    if kind is ProvenanceKind.DERIVED and not derived_from:
        data["evidence"] = evidence
    return Finding(**data)
