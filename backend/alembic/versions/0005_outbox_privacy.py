"""graph_outbox privacy: drop personal values from payloads and orphaned events

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-23 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Entity events used to carry normalized_value/display_name; the sync only needs the id.
    op.execute(
        sa.text(
            "UPDATE graph_outbox SET payload = '{}', last_error = NULL "
            "WHERE aggregate_type = 'entity'"
        )
    )
    # Events of investigations that were already deleted (the table has no FK on purpose).
    op.execute(
        sa.text(
            "DELETE FROM graph_outbox WHERE operation <> 'delete_investigation' "
            "AND investigation_id NOT IN (SELECT id FROM investigations)"
        )
    )


def downgrade() -> None:
    # Irreversible by design: the removed personal data must not come back.
    pass
