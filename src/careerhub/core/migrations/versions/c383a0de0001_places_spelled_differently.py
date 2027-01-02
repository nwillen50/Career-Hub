"""Database migration c383a0de0001.

one job on two boards is one job, also when each spells its place differently

"Waltham, Massachusetts, United States" and "Waltham, MA", or "Remote" and "Flexible / Remote", gave
two keys. So a job the user had applied to came back as The Muse's copy (CH-383). Each posting gets
its new key, and postings that now have the same one are linked where that is certain. The rule is
written out here, because the application's own may change again.

Previous migration: 'c331a0de0001'
Created: 2027-01-02 02:30:00
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c383a0de0001"
down_revision: str | None = "c331a0de0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_WORD = re.compile(r"(?<![^\W_])(?:c\+\+|[cf]#)|[^\W_]+")
_LETTERS = str.maketrans(
    {"ł": "l", "ø": "o", "đ": "d", "ß": "ss", "æ": "ae", "œ": "oe"}
    | {"ð": "d", "þ": "th", "ı": "i", "ə": "e"}
)
_NEXT = re.compile(r"\s*(?:\||\s/\s)")
_ENDS = re.compile(r"[,()]|\s[-\u2013\u2014]\s")
_COUNTRY = ("us", "usa", "u s", "u s a", "united states", "united states of america")
_ONLY_REMOTE = set("remote flexible anywhere us usa u s a united states of america".split())
_MODES = ("hybrid", "onsite", "on site", "in office", "in person")
_SHORT = {"new york city": "new york", "nyc": "new york", "sf": "san francisco"}
_STATE_OF = {
    "new york": "ny", "san francisco": "ca", "los angeles": "ca", "san diego": "ca",
    "palo alto": "ca", "mountain view": "ca", "sunnyvale": "ca", "boston": "ma", "seattle": "wa",
    "chicago": "il", "denver": "co", "austin": "tx", "houston": "tx", "dallas": "tx",
    "atlanta": "ga", "philadelphia": "pa", "pittsburgh": "pa", "minneapolis": "mn",
}  # fmt: skip
_STATES = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca",
    "colorado": "co", "connecticut": "ct", "delaware": "de", "district of columbia": "dc",
    "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id", "illinois": "il",
    "indiana": "in", "iowa": "ia", "kansas": "ks", "kentucky": "ky", "louisiana": "la",
    "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi", "minnesota": "mn",
    "mississippi": "ms", "missouri": "mo", "montana": "mt", "nebraska": "ne", "nevada": "nv",
    "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm", "new york": "ny",
    "north carolina": "nc", "north dakota": "nd", "ohio": "oh", "oklahoma": "ok", "oregon": "or",
    "pennsylvania": "pa", "rhode island": "ri", "south carolina": "sc", "south dakota": "sd",
    "tennessee": "tn", "texas": "tx", "utah": "ut", "vermont": "vt", "virginia": "va",
    "washington": "wa", "west virginia": "wv", "wisconsin": "wi", "wyoming": "wy", "d c": "dc",
}  # fmt: skip


def _squash(text: str) -> str:
    text = re.sub("[\u2122\u2120\u00ae\u00a9\u00b2\u00b3\u00b9\u00aa\u00ba]", " ", text)
    split = unicodedata.normalize("NFD", unicodedata.normalize("NFKC", text).lower())
    kept = re.sub(r"[\u0300-\u036f]", "", split)
    return " ".join(_WORD.findall(unicodedata.normalize("NFC", kept).translate(_LETTERS)))


def _place(location: str | None) -> str:
    first = (location or "").split(";")[0]
    words = set(_squash(first).split())
    if "remote" in words and not words - _ONLY_REMOTE:
        return "remote"
    first = _NEXT.split(first)[0] or first
    parts = [part for text in _ENDS.split(first) if (part := _squash(text))]
    parts = [part for part in parts if part not in _MODES] or parts
    if len(parts) > 1 and parts[-1] in _COUNTRY:
        parts.pop()
    parts[:1] = [_SHORT.get(part, part) for part in parts[:1]]
    if len(parts) > 1:
        parts[-1] = _STATES.get(parts[-1], parts[-1])
    elif parts and parts[0] in _STATE_OF:
        parts.append(_STATE_OF[parts[0]])
    return " ".join(parts)


def upgrade() -> None:
    """Apply this migration."""
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT job.id, company.name_key, job.title, job.location, job.dedupe_key FROM job "
            "JOIN company ON company.id = job.company_id"
        )
    ).fetchall()
    changed: set[str] = set()
    for job_id, company, title, location, saved in rows:
        parts = "|".join((company, _squash(title), _place(location)))
        key = hashlib.sha256(parts.encode()).hexdigest()
        if key != saved:
            changed.add(key)
            bind.execute(
                sa.text("UPDATE job SET dedupe_key = :key WHERE id = :id"),
                {"key": key, "id": job_id},
            )
    for key in sorted(changed):
        # Two postings at one source are two openings, and nothing says which one a copy belongs to.
        # But a closed one followed by a new one is the same opening, posted again (CH-315).
        for which in ("1 = 1", "status != 'closed'"):
            _link(bind, key, which)


def _link(bind: sa.Connection, key: str, which: str) -> None:
    """Link the originals with `key`, among the postings `which` chooses, if no source has two."""
    found = bind.execute(
        sa.text(
            "SELECT id, source_id, duplicate_of_id FROM job "
            f"WHERE dedupe_key = :key AND {which} ORDER BY first_seen_at, id"
        ),
        {"key": key},
    ).fetchall()
    if len({source for _, source, _ in found}) < len(found):
        return
    first, *others = [job_id for job_id, _, original in found if original is None] or [None]
    for other in others:
        for column in ("id", "duplicate_of_id"):  # one at a time, so each uses its index
            bind.execute(
                sa.text(f"UPDATE job SET duplicate_of_id = :first WHERE {column} = :other"),
                {"first": first, "other": other},
            )


def downgrade() -> None:
    """Undo this migration: nothing to do, since any key only decides which postings are one job."""
