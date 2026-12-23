"""Database migration a4d27c81e6b3.

index the link between copies of a job, which every list of jobs follows

Previous migration: '5c1f0d3b9a27'
Created: 2026-12-23 08:55:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "a4d27c81e6b3"
down_revision: str | None = "5c1f0d3b9a27"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply this migration."""
    with op.batch_alter_table("job", schema=None) as batch_op:
        batch_op.create_index("ix_job_duplicate_of_id", ["duplicate_of_id"], unique=False)


def downgrade() -> None:
    """Undo this migration."""
    with op.batch_alter_table("job", schema=None) as batch_op:
        batch_op.drop_index("ix_job_duplicate_of_id")
