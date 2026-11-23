"""score_contributions.provenance_kind: snapshot of what each contribution is made of

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-23 20:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "score_contributions",
        sa.Column("provenance_kind", sa.String(length=32), nullable=True),
    )
    op.execute(
        sa.text(
            "UPDATE score_contributions SET provenance_kind = "
            "(SELECT f.provenance_kind FROM findings f WHERE f.id = score_contributions.finding_id) "
            "WHERE finding_id IS NOT NULL"
        )
    )
    op.execute(
        sa.text(
            "UPDATE score_contributions SET provenance_kind = "
            "(SELECT r.provenance_kind FROM relationships r "
            "WHERE r.id = score_contributions.relationship_id) "
            "WHERE relationship_id IS NOT NULL"
        )
    )
    # The subject was retracted (FK SET NULL): only relationship rules can end up here, and a
    # historical score must never show them as observations.
    op.execute(
        sa.text(
            "UPDATE score_contributions SET provenance_kind = 'CORRELATED' "
            "WHERE provenance_kind IS NULL AND rule_id LIKE 'correlation.%'"
        )
    )
    op.execute(
        sa.text(
            "UPDATE score_contributions SET provenance_kind = 'OBSERVED' "
            "WHERE provenance_kind IS NULL"
        )
    )
    op.alter_column("score_contributions", "provenance_kind", nullable=False)


def downgrade() -> None:
    op.drop_column("score_contributions", "provenance_kind")
