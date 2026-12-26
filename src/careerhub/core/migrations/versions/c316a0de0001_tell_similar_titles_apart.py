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
    text = re.sub("[\u2122\u2120\u00ae\u00a9\u00b2\u00b3\u00b9\u00aa\u00ba]", " ", text)
    split = unicodedata.normalize("NFD", unicodedata.normalize("NFKC", text).lower())
    kept = re.sub(r"[\u0300-\u036f]", "", split)
    return " ".join(_WORD.findall(unicodedata.normalize("NFC", kept).translate(_LETTERS)))


def _first(location: str | None) -> str:
    return (location or "").split(";")[0]


def _confused(one: tuple[str, str], other: tuple[str, str]) -> bool:
    """Say whether two postings (title, place) were one job only by the old rule."""
    places = _new(one[1]), _new(other[1])
    titles = _old(one[0]) == _old(other[0]) and _new(one[0]) != _new(other[0])
    return titles or (all(places) and _old(one[1]) == _old(other[1]) and places[0] != places[1])


def upgrade() -> None:
    """Apply this migration."""
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT job.id, company.name_key, job.title, job.location, job.duplicate_of_id, "
            "job.dedupe_key, job.source_id, job.status, source.kind FROM job "
            "JOIN company ON company.id = job.company_id JOIN source ON source.id = job.source_id "
            "ORDER BY job.first_seen_at, job.id"
        )
    ).fetchall()
    said = {row[0]: (row[2], _first(row[3])) for row in rows}
    freed: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
    originals: dict[str, list[tuple[bool, int, int]]] = defaultdict(list)
    for job_id, company, title, location, original, saved, source, status, kind in rows:
        parts = "|".join((company, _new(title), _new(_first(location))))
        key = hashlib.sha256(parts.encode()).hexdigest()
        if key != saved:
            bind.execute(
                sa.text("UPDATE job SET dedupe_key = :key WHERE id = :id"),
                {"key": key, "id": job_id},
            )
        if original is None:
            originals[key].append((status == "closed", job_id, source))
        elif original in said and _confused(said[job_id], said[original]):
            freed[key].append((job_id, source, kind))
    # A freed posting is a copy of the right job, if another source has it; else the first freed one
    # is a job, and the others are its copies. A search site repeats itself (ADR-0011).
    for key, postings in freed.items():
        first: tuple[int, int] | None = None
        for job_id, source, kind in postings:
            right = next((one for _, one, home in sorted(originals[key]) if home != source), None)
            if right is None and first and (first[1] != source or kind == "themuse"):
                right = first[0]
            if right is None and first is None:
                first = (job_id, source)
            bind.execute(
                sa.text("UPDATE job SET duplicate_of_id = :right WHERE id = :id"),
                {"right": right, "id": job_id},
            )


def downgrade() -> None:
    """Undo this migration: nothing to do, since any key only decides which postings are one job."""
