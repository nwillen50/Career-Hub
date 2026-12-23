"""Database migration 5c1f0d3b9a27.

remember what the tracker said before a reaction, so that Undo can restore it

Previous migration: '254b6ffc065d'
Created: 2026-12-23 07:55:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5c1f0d3b9a27"
down_revision: str | None = "254b6ffc065d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply this migration."""
    with op.batch_alter_table("feedback", schema=None) as batch_op:
        batch_op.add_column(sa.Column("tracker_change", sa.JSON(), nullable=True))


def downgrade() -> None:
    """Undo this migration."""
    with op.batch_alter_table("feedback", schema=None) as batch_op:
        batch_op.drop_column("tracker_change")
