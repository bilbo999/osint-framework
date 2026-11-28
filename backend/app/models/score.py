"""scores and score_contributions tables (Phase 7)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.types import JSONType, NullableJSONType, UTCDateTime, enum_column
from app.domain.enums import ProvenanceKind


class ScoreRow(Base):
    __tablename__ = "scores"

    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    investigation_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("investigations.id", ondelete="CASCADE"), index=True
    )
    exposure: Mapped[float] = mapped_column(sa.Float)
    confidence: Mapped[float] = mapped_column(sa.Float)
    breakdown: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    config_sha256: Mapped[str | None] = mapped_column(sa.String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    # ADR-029 (11): NULL in every score stored before the normalized scale (never backfilled).
    normalized_total: Mapped[float | None] = mapped_column(sa.Float)
    attainable_max: Mapped[float | None] = mapped_column(sa.Float)
    coverage: Mapped[float | None] = mapped_column(sa.Float)
    scale_version: Mapped[str | None] = mapped_column(sa.String(64))
    reference_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    __table_args__ = (
        sa.CheckConstraint("exposure >= 0 AND exposure <= 100", name="exposure_range"),
        sa.CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence_range"),
        sa.CheckConstraint(
            "normalized_total IS NULL OR (normalized_total >= 0 AND normalized_total <= 100)",
            name="normalized_total_range",
        ),
        sa.CheckConstraint(
            "coverage IS NULL OR (coverage >= 0 AND coverage <= 1)", name="coverage_range"
        ),
        sa.CheckConstraint(
            "attainable_max IS NULL OR attainable_max >= 0", name="attainable_max_non_negative"
        ),
    )


class ScoreContributionRow(Base):
    """One clickable component of a Score: the finding or relationship that added `points`."""

    __tablename__ = "score_contributions"

    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    score_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("scores.id", ondelete="CASCADE"), index=True
    )
    #: Order inside the score (category, rule, best contribution first), so reads are stable.
    position: Mapped[int] = mapped_column(sa.Integer)
    category: Mapped[str] = mapped_column(sa.String(32))
    rule_id: Mapped[str] = mapped_column(sa.String(64))
    # SET NULL: a retracted relationship must not erase the historical score that used it.
    finding_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("findings.id", ondelete="SET NULL"), index=True
    )
    relationship_id: Mapped[UUID | None] = mapped_column(
        sa.ForeignKey("relationships.id", ondelete="SET NULL")
    )
    points: Mapped[float] = mapped_column(sa.Float)
    explanation: Mapped[str] = mapped_column(sa.Text)
    #: Snapshot of the provenance behind the points: the finding may be retracted later.
    provenance_kind: Mapped[ProvenanceKind] = mapped_column(enum_column(ProvenanceKind))
    #: ADR-029 (9): confidence, breakdown, multiplier and subject when computed (NULL before).
    snapshot: Mapped[dict[str, Any] | None] = mapped_column(NullableJSONType)

    __table_args__ = (
        sa.CheckConstraint("points >= 0", name="points_non_negative"),
        sa.CheckConstraint("finding_id IS NULL OR relationship_id IS NULL", name="single_subject"),
    )
