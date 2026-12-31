"""Database migration c322a0de0001.

add person linkedin_connected

Previous migration: 'c316a0de0001'
Created: 2026-12-27
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c322a0de0001"
down_revision: str | None = "c316a0de0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the column; everyone who came from LinkedIn's export is a connection.

    Someone first known from an alumni list becomes one at the next LinkedIn import.
    """
    op.add_column(
        "person",
        sa.Column("linkedin_connected", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.execute("UPDATE person SET linkedin_connected = 1 WHERE origin = 'linkedin_export'")


def downgrade() -> None:
    """Undo this migration. Not in batch mode: that rebuilds the table, which other tables use."""
    op.drop_column("person", "linkedin_connected")
