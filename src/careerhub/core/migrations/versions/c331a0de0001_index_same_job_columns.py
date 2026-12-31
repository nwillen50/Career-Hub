"""Database migration c331a0de0001.

index the columns that tell which postings are one job, so that no page reads every job's text; and
index the link between copies only where there is one

Previous migration: 'c322a0de0001'
Created: 2026-12-28 02:30:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c331a0de0001"
down_revision: str | None = "c322a0de0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = (
    "company_id", "source_id", "title", "location", "status", "first_seen_at", "last_seen_at",
    "dedupe_key", "duplicate_of_id",
)  # fmt: skip


def upgrade() -> None:
    """Apply this migration."""
    op.create_index("ix_job_same_job", "job", list(COLUMNS), unique=False)
    op.drop_index("ix_job_duplicate_of_id", table_name="job")
    op.create_index(
        "ix_job_duplicate_of_id",
        "job",
        ["duplicate_of_id"],
        unique=False,
        sqlite_where=sa.text("duplicate_of_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Undo this migration."""
    op.drop_index("ix_job_duplicate_of_id", table_name="job")
    op.create_index("ix_job_duplicate_of_id", "job", ["duplicate_of_id"], unique=False)
    op.drop_index("ix_job_same_job", table_name="job")
