"""exposure score (Phase 7): score_contributions table

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-22 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "score_contributions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("score_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("rule_id", sa.String(length=64), nullable=False),
        sa.Column("finding_id", sa.Uuid(), nullable=True),
        sa.Column("relationship_id", sa.Uuid(), nullable=True),
        sa.Column("points", sa.Float(), nullable=False),
        sa.Column("explanation", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "finding_id IS NULL OR relationship_id IS NULL",
            name=op.f("ck_score_contributions_single_subject"),
        ),
        sa.CheckConstraint("points >= 0", name=op.f("ck_score_contributions_points_non_negative")),
        sa.ForeignKeyConstraint(
            ["finding_id"],
            ["findings.id"],
            name=op.f("fk_score_contributions_finding_id_findings"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["relationship_id"],
            ["relationships.id"],
            name=op.f("fk_score_contributions_relationship_id_relationships"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["score_id"],
            ["scores.id"],
            name=op.f("fk_score_contributions_score_id_scores"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_score_contributions")),
    )
    op.create_index(
        op.f("ix_score_contributions_score_id"), "score_contributions", ["score_id"], unique=False
    )
    op.create_index(
        op.f("ix_score_contributions_finding_id"),
        "score_contributions",
        ["finding_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_score_contributions_finding_id"), table_name="score_contributions")
    op.drop_index(op.f("ix_score_contributions_score_id"), table_name="score_contributions")
    op.drop_table("score_contributions")
