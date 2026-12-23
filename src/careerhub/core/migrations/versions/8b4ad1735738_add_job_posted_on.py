"""Database migration 8b4ad1735738.

add job posted_on

Previous migration: 'd196a0de0001'
Created: 2026-12-23 05:56:30.311398
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime

import sqlalchemy as sa  # noqa: F401  (used by most migrations, not all)
from alembic import op  # noqa: F401  (used by most migrations, not all)

import careerhub.core.models.base  # noqa: F401  (autogenerate writes UTCDateTime columns as this)

revision: str = "8b4ad1735738"
down_revision: str | None = "d196a0de0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


#: Where each source keeps its posting date, best first (as in `modules/jobs/age.py` on this day; a
#: migration keeps its own copy, so a later change there can't change what this one did).
_DATE_FIELDS = ("first_published", "publishedAt", "publication_date", "createdAt", "updated_at")


def _stated_date(payload: object) -> date | None:
    """Return the posting date in a source's saved record, or None."""
    record = payload if isinstance(payload, dict) else {}
    for key in _DATE_FIELDS:
        value = record.get(key)
        try:
            if isinstance(value, str) and value.strip():
                found = datetime.fromisoformat(value.strip().replace("Z", "+00:00")).date()
            elif isinstance(value, int | float) and not isinstance(value, bool):
                found = datetime.fromtimestamp(value / 1000 if value > 1e11 else value, UTC).date()
            else:
                continue
        except (ValueError, OverflowError, OSError):
            continue
        if found <= datetime.now(UTC).date():
            return found
    return None


def upgrade() -> None:
    """Add the column, and fill it for the jobs already stored."""
    with op.batch_alter_table("job", schema=None) as batch_op:
        batch_op.add_column(sa.Column("posted_on", sa.Date(), nullable=True))
    job = sa.table(
        "job", sa.column("id"), sa.column("raw_payload", sa.JSON), sa.column("posted_on", sa.Date)
    )
    bind = op.get_bind()
    for job_id, payload in bind.execute(sa.select(job.c.id, job.c.raw_payload)).all():
        stated = _stated_date(payload)
        if stated is not None:
            bind.execute(job.update().where(job.c.id == job_id).values(posted_on=stated))


def downgrade() -> None:
    """Undo this migration. Not in batch mode: that rebuilds the table, which other tables use."""
    op.drop_column("job", "posted_on")
