"""Database migration c316a0de0001.

tell "C++ Developer" from "C# Developer", and titles in other alphabets apart

Postings were compared by their a-z letters and digits only, so both were "c developer", and every
title in Japanese or Russian was the same empty one: jobs were hidden as copies of another (CH-316).
Each posting gets its new key, and one that was linked only because of that is a job again. The rule
is written out here, because the application's own may change again.

Previous migration: 'c306a0de0001'
Created: 2026-12-26 02:00:00
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c316a0de0001"
down_revision: str | None = "c306a0de0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_WORD = re.compile(r"(?<![^\W_])(?:c\+\+|[cf]#)|[^\W_]+")
_LETTERS = str.maketrans(
    {"ł": "l", "ø": "o", "đ": "d", "ß": "ss", "æ": "ae", "œ": "oe"}
    | {"ð": "d", "þ": "th", "ı": "i", "ə": "e"}
)


def _old(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _new(text: str) -> str:
    split = unicodedata.normalize("NFD", unicodedata.normalize("NFKC", text).lower())
    kept = re.sub(r"[\u0300-\u036f]", "", split)
    return " ".join(_WORD.findall(unicodedata.normalize("NFC", kept).translate(_LETTERS)))


def upgrade() -> None:
    """Apply this migration."""
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT job.id, company.name_key, job.title, job.location, job.duplicate_of_id, "
            "job.dedupe_key, job.source_id FROM job JOIN company ON company.id = job.company_id "
            "ORDER BY job.first_seen_at, job.id"
        )
    ).fetchall()
    titles = {row[0]: row[2] for row in rows}
    freed: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for job_id, company, title, location, original, saved, source in rows:
        place = (location or "").split(";")[0]
        parts = "|".join((company, _new(title), _new(place)))
        key = hashlib.sha256(parts.encode()).hexdigest()
        if key != saved:
            bind.execute(
                sa.text("UPDATE job SET dedupe_key = :key WHERE id = :id"),
                {"key": key, "id": job_id},
            )
        other = titles.get(original)
        if other is not None and _old(other) == _old(title) and _new(other) != _new(title):
            bind.execute(
                sa.text("UPDATE job SET duplicate_of_id = NULL WHERE id = :id"), {"id": job_id}
            )
            freed[key].append((job_id, source))
    # Two sources' postings of the freed job are still one job.
    for postings in freed.values():
        first, home = postings[0]
        for job_id, source in postings[1:]:
            if source != home:
                bind.execute(
                    sa.text("UPDATE job SET duplicate_of_id = :first WHERE id = :id"),
                    {"first": first, "id": job_id},
                )


def downgrade() -> None:
    """Undo this migration: nothing to do, since any key only decides which postings are one job."""
