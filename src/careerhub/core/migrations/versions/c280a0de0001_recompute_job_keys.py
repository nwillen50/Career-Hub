"""Database migration c280a0de0001.

compare postings by the company's current key and the first place

Jobs that arrived after their company was merged were saved with the old name's key, and jobs with
several places with all of them (CH-280, CH-278). New postings are compared differently now, so
these rows get the new key; otherwise the next source to list one of them would show it twice. The
rule is written out here, because the application's own may change again.

Previous migration: 'a4d27c81e6b3'
Created: 2026-12-24 06:40:00
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c280a0de0001"
down_revision: str | None = "a4d27c81e6b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def upgrade() -> None:
    """Apply this migration."""
    bind = op.get_bind()
    jobs = bind.execute(
        sa.text(
            "SELECT job.id, company.name_key, job.title, job.location FROM job "
            "JOIN company ON company.id = job.company_id "
            "WHERE company.merged_keys IS NOT NULL OR job.location LIKE '%;%'"
        )
    ).fetchall()
    for job_id, company, title, location in jobs:
        parts = "|".join((company, _squash(title), _squash((location or "").split(";")[0])))
        bind.execute(
            sa.text("UPDATE job SET dedupe_key = :key WHERE id = :id"),
            {"key": hashlib.sha256(parts.encode()).hexdigest(), "id": job_id},
        )


def downgrade() -> None:
    """Undo this migration: nothing to do, since any key only decides which postings are one job."""
