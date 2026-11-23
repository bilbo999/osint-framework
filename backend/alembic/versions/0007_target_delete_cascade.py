"""Removing a target removes its data: findings.target_id and targets.parent_target_id CASCADE

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-24 09:00:00

Until now `findings.target_id` was ON DELETE SET NULL: the findings of a removed target stayed in
the investigation, kept feeding the correlation and the Exposure Score, and showed up with
`target_id: null` (review M4). Findings can only be written for an existing target (the persister
checks it), so a finding without target is, by construction, a leftover of a removed one: they
are deleted here, together with the evidence nothing references any more. Entities and
relationships derived from them are refreshed (and the dead ones pruned) by the next correlation.

The foreign keys become ON DELETE CASCADE so the database itself guarantees it from now on (the
service also deletes explicitly, to purge evidence and re-run the analysis). Pivot children are
removed with their parent for the same reason.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(sa.text("DELETE FROM findings WHERE target_id IS NULL"))
    op.execute(
        sa.text(
            "DELETE FROM evidence WHERE id NOT IN (SELECT evidence_id FROM findings "
            "WHERE evidence_id IS NOT NULL)"
        )
    )

    op.drop_constraint("fk_findings_target_id_targets", "findings", type_="foreignkey")
    op.create_foreign_key(
        "fk_findings_target_id_targets",
        "findings",
        "targets",
        ["target_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_constraint("fk_targets_parent_target_id_targets", "targets", type_="foreignkey")
    op.create_foreign_key(
        "fk_targets_parent_target_id_targets",
        "targets",
        "targets",
        ["parent_target_id"],
        ["id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    # The deleted leftovers cannot come back; only the foreign keys are restored.
    op.drop_constraint("fk_targets_parent_target_id_targets", "targets", type_="foreignkey")
    op.create_foreign_key(
        "fk_targets_parent_target_id_targets",
        "targets",
        "targets",
        ["parent_target_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.drop_constraint("fk_findings_target_id_targets", "findings", type_="foreignkey")
    op.create_foreign_key(
        "fk_findings_target_id_targets",
        "findings",
        "targets",
        ["target_id"],
        ["id"],
        ondelete="SET NULL",
    )
