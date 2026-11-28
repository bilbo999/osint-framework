"""Exposure Score normalized by coverage (ADR-029): scale columns on scores, snapshot per contribution

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-28 12:00:00

`scores` gains `normalized_total`, `attainable_max`, `coverage`, `scale_version` and
`reference_at`; `score_contributions` gains `snapshot` (JSON). Every column is nullable and nothing
is backfilled: a score stored before this revision was computed on the old scale, so it keeps NULL
there and the API presents it as "legacy scale" (ADR-029 (11)). Adding nullable columns without a
default does not rewrite the tables in PostgreSQL.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.db.types import NullableJSONType, UTCDateTime

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECKS = (
    (
        "normalized_total_range",
        "normalized_total IS NULL OR (normalized_total >= 0 AND normalized_total <= 100)",
    ),
    ("coverage_range", "coverage IS NULL OR (coverage >= 0 AND coverage <= 1)"),
    ("attainable_max_non_negative", "attainable_max IS NULL OR attainable_max >= 0"),
)


def upgrade() -> None:
    op.add_column("scores", sa.Column("normalized_total", sa.Float(), nullable=True))
    op.add_column("scores", sa.Column("attainable_max", sa.Float(), nullable=True))
    op.add_column("scores", sa.Column("coverage", sa.Float(), nullable=True))
    op.add_column("scores", sa.Column("scale_version", sa.String(length=64), nullable=True))
    op.add_column("scores", sa.Column("reference_at", UTCDateTime(), nullable=True))
    for name, condition in _CHECKS:
        op.create_check_constraint(op.f(f"ck_scores_{name}"), "scores", condition)
    op.add_column("score_contributions", sa.Column("snapshot", NullableJSONType, nullable=True))


def downgrade() -> None:
    op.drop_column("score_contributions", "snapshot")
    for name, _ in reversed(_CHECKS):
        op.drop_constraint(op.f(f"ck_scores_{name}"), "scores", type_="check")
    for column in (
        "reference_at",
        "scale_version",
        "coverage",
        "attainable_max",
        "normalized_total",
    ):
        op.drop_column("scores", column)
