"""entity resolution and correlation (Phase 5): conflicts table, entity/relationship detail columns

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-21 17:46:33
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.db.types import JSONType, UTCDateTime

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "conflicts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("investigation_id", sa.Uuid(), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.Column("attribute", sa.String(length=64), nullable=False),
        sa.Column("values", JSONType, nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["entity_id"],
            ["entities.id"],
            name=op.f("fk_conflicts_entity_id_entities"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["investigation_id"],
            ["investigations.id"],
            name=op.f("fk_conflicts_investigation_id_investigations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_conflicts")),
        sa.UniqueConstraint(
            "investigation_id", "entity_id", "attribute", name=op.f("uq_conflicts_entity_attribute")
        ),
    )
    op.create_index(
        op.f("ix_conflicts_investigation_id"), "conflicts", ["investigation_id"], unique=False
    )
    op.add_column(
        "entities",
        sa.Column("finding_ids", JSONType, server_default="[]", nullable=False),
    )
    op.add_column("entities", sa.Column("sources", JSONType, server_default="[]", nullable=False))
    op.add_column(
        "entities",
        sa.Column("is_synthetic", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column(
        "entities", sa.Column("corroborated_by", JSONType, server_default="{}", nullable=False)
    )
    op.add_column(
        "relationships", sa.Column("evidence", JSONType, server_default="[]", nullable=False)
    )
    op.add_column(
        "relationships",
        sa.Column("created_by", sa.String(length=80), server_default="correlation", nullable=False),
    )
    op.add_column(
        "relationships", sa.Column("metadata", JSONType, server_default="{}", nullable=False)
    )


def downgrade() -> None:
    op.drop_column("relationships", "metadata")
    op.drop_column("relationships", "created_by")
    op.drop_column("relationships", "evidence")
    op.drop_column("entities", "corroborated_by")
    op.drop_column("entities", "is_synthetic")
    op.drop_column("entities", "sources")
    op.drop_column("entities", "finding_ids")
    op.drop_index(op.f("ix_conflicts_investigation_id"), table_name="conflicts")
    op.drop_table("conflicts")
