"""Database migration c306a0de0001.

link the postings of one job that only got the same key in c280a0de0001

That migration gave jobs with several places the key of the first one, the same as another source's
posting of the job, but left both as originals. New postings are linked when they arrive; these
arrived before, so the job was listed twice until it closed.

Previous migration: 'c280a0de0001'
Created: 2026-12-25 12:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c306a0de0001"
down_revision: str | None = "c280a0de0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply this migration."""
    bind = op.get_bind()
    # Two postings at one source are two openings, and nothing says which one a copy belongs to.
    keys = bind.execute(
        sa.text(
            "SELECT dedupe_key FROM job GROUP BY dedupe_key "
            "HAVING count(*) > 1 AND count(DISTINCT source_id) = count(*) "
            "AND sum(duplicate_of_id IS NULL) > 1"
        )
    ).fetchall()
    for (key,) in keys:
        first, *others = bind.execute(
            sa.text(
                "SELECT id FROM job WHERE dedupe_key = :key AND duplicate_of_id IS NULL "
                "ORDER BY first_seen_at, id"
            ),
            {"key": key},
        ).scalars()
        for other in others:
            for column in ("id", "duplicate_of_id"):  # one at a time, so each uses its index
                bind.execute(
                    sa.text(f"UPDATE job SET duplicate_of_id = :first WHERE {column} = :other"),
                    {"first": first, "other": other},
                )


def downgrade() -> None:
    """Undo this migration: nothing to do, since the postings are one job either way."""
