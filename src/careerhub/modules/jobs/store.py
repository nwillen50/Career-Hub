"""Saves normalized postings: one row per posting, no duplicates, closed when they disappear.

Every source adapter turns its feed into `NormalizedJob`s and hands a *complete* listing of one
source to `store_jobs`. Rules:

- A posting is identified by (source, external id). Seeing it again refreshes `last_seen_at` and
  its text, and reopens it if it had been closed.
- A posting the source no longer lists is marked `closed` (it is never deleted).
- A posting whose company, title, and location match one already stored from *another* source is
  linked to it with `duplicate_of_id`, so ranking can show each job once.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, Select, and_, or_, select
from sqlalchemy.orm import Session, aliased

from careerhub.core.companies import get_or_create_company, suggest_merges
from careerhub.core.models import Application, Company, Job, Source, utcnow
from careerhub.core.names import company_key
from careerhub.core.settings import SettingsError, load_settings
from careerhub.modules.jobs.age import stated_date
from careerhub.modules.jobs.places import US_STATES, drop_accents


@dataclass(frozen=True)
class NormalizedJob:
    """A posting in the one shape every adapter produces."""

    company_name: str
    external_id: str
    title: str
    url: str
    location: str | None = None
    raw_text: str | None = None
    raw_payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IngestReport:
    """What one `store_jobs` call did."""

    new: int = 0
    seen_again: int = 0
    reopened: int = 0
    closed: int = 0
    duplicates: int = 0
    #: A line for the nightly summary, e.g. "Acme: all 7 jobs closed".
    note: str | None = None


#: Signs that NFKC would turn into letters or digits: "Copilot\u2122" is "Copilot", not "copilottm".
_SIGNS = re.compile("[\u2122\u2120\u00ae\u00a9\u00b2\u00b3\u00b9\u00aa\u00ba]")
#: A word in any alphabet. "C++", "C#" and "F#" are words, or their jobs would be one job (CH-316).
_WORD = re.compile(r"(?<![^\W_])(?:c\+\+|[cf]#)|[^\W_]+")


def squash(text: str | None) -> str:
    """Return the words in lowercase, without accents, so trivial differences don't matter."""
    plain = drop_accents(unicodedata.normalize("NFKC", _SIGNS.sub(" ", text or "")))
    return " ".join(_WORD.findall(plain))


#: What stands between two places, besides ";": "Boston, MA / Remote", "Boston | New York".
_NEXT_PLACE = re.compile(r"\s*\|\s*|\s/\s")
#: What stands between the parts of one: "Boston, MA (Hybrid)", "Hybrid - Boston, MA".
_PLACE_ENDS = re.compile(r"[,()]|\s[-\u2013\u2014]\s")
_THIS_COUNTRY = ("us", "usa", "u s", "u s a", "united states", "united states of america")
_ONLY_REMOTE = set(
    "remote flexible anywhere fully within in the us usa u s a united states of america".split()
)
_WORK_MODES = ("hybrid", "onsite", "on site", "in office", "in person")
_NO_PLACE = (*_WORK_MODES, *_THIS_COUNTRY, "remote", "flexible", "anywhere", "multiple locations")
_OTHER_NAMES = {
    "new york city": "new york", "nyc": "new york", "sf": "san francisco",
    "saint louis": "st louis", "saint paul": "st paul", "united kingdom": "uk",
}  # fmt: skip
#: Cities that boards often write without their state. A fixed list, as it decides saved keys.
_STATE_OF = {
    "new york": "ny", "san francisco": "ca", "los angeles": "ca", "san diego": "ca",
    "palo alto": "ca", "mountain view": "ca", "sunnyvale": "ca", "boston": "ma", "seattle": "wa",
    "chicago": "il", "denver": "co", "austin": "tx", "houston": "tx", "dallas": "tx",
    "atlanta": "ga", "philadelphia": "pa", "pittsburgh": "pa", "minneapolis": "mn",
}  # fmt: skip
_STATE_CODES = {name: code.lower() for code, name in US_STATES.items()} | {
    "d c": "dc", "puerto rico": "pr", "guam": "gu", "virgin islands": "vi",
}  # fmt: skip


def first_place(location: str | None) -> str:
    """Return the first place of a job, ready to compare.

    A job's other offices come and go, and sources list more or fewer of them, so only the first
    tells whether two postings are one job (CH-278). Each source has its own way to write it, so
    "Waltham, Massachusetts, United States" is "waltham ma", "Flexible / Remote" is "remote", and
    "Boston" is "boston ma" (CH-383). The result is saved in each job's `dedupe_key`: whoever
    changes it here also writes a migration.
    """
    first = (location or "").split(";")[0]
    words = set(squash(first).split())
    if "remote" in words and words <= _ONLY_REMOTE:
        return "remote"
    spots = [squash(spot) for spot in _NEXT_PLACE.split(first)]
    named = [n for n, spot in enumerate(spots) if spot and spot not in _NO_PLACE]
    chosen = _NEXT_PLACE.split(first)[named[0]] if named else first
    parts = [part for text in _PLACE_ENDS.split(chosen) if (part := squash(text))]
    parts = [part for part in parts if part not in _WORK_MODES] or parts
    for end in (-1, 0):  # "Boston, MA, USA" and "United States - Boston, MA"
        if len(parts) > 1 and parts[end] in _THIS_COUNTRY:
            parts.pop(end)
    if len(parts) == 1 and parts[0] not in _STATE_CODES:  # "Boston Massachusetts"
        for name, code in sorted(_STATE_CODES.items(), key=lambda s: -len(s[0])):
            if parts[0].endswith(f" {name}"):
                parts = [parts[0].removesuffix(f" {name}"), code]
                break
    parts = [_OTHER_NAMES.get(part, part) for part in parts]
    if len(parts) == 2 and parts[0] in _STATE_CODES.values() and parts[1] not in _STATE_CODES:
        if parts[1] not in _STATE_CODES.values():
            parts.reverse()  # "MA - Boston"
    if len(parts) > 1:
        parts[-1] = _STATE_CODES.get(parts[-1], parts[-1])
    elif parts:
        parts += [_STATE_OF[parts[0]]] if parts[0] in _STATE_OF else []
        parts = ["us"] if parts[0] in _THIS_COUNTRY else parts
    if named and "remote" in spots[: named[0]]:
        parts.insert(0, "remote")  # "Remote | Canada" isn't the office there
    return " ".join(parts)


def dedupe_key(
    company_name: str,
    title: str,
    location: str | None,
    aliases: Mapping[str, str] | None = None,
) -> str:
    """Return the hash that two postings of the same job share, whatever their source."""
    parts = "|".join((company_key(company_name, aliases), squash(title), first_place(location)))
    return hashlib.sha256(parts.encode()).hexdigest()


@dataclass
class _Kept:
    """A job that stays one card: its original, and the boards with an open posting of it."""

    original: Job
    boards: set[int]
    is_open: bool


def link_duplicates(
    session: Session, keys: Sequence[str], only: Collection[int] | None = None
) -> dict[int, tuple[int | None, int]]:
    """Link postings that share a duplicate key across sources to the earliest one (CH-154).

    Used after a company merge, when postings that were different companies' become one job.
    A posting already linked is left alone. As in `_original`, each open posting of a board takes a
    different original, so two openings there stay two (CH-329); a search site repeats itself.
    A board's own later posting joins its earlier one only when that has ended and another source's
    copy stands in for it. With `only`, no other posting gets a link. Returns, for each posting it
    linked anew, the link before and after.
    """
    searches = set(session.scalars(select(Source.id).where(Source.kind.in_(SEARCH_KINDS))))
    changed: dict[int, tuple[int | None, int]] = {}
    for key in set(keys):
        rows = list(
            session.scalars(
                select(Job).where(Job.dedupe_key == key).order_by(Job.first_seen_at, Job.id)
            )
        )
        kept: list[_Kept] = []
        apart = [row for row in rows if row.duplicate_of_id is None]
        if only is not None:
            apart.sort(key=lambda job: job.id in only)  # the ones to link come last
        for job in apart:
            copies = list(session.scalars(select(Job).where(Job.duplicate_of_id == job.id)))
            still = [posting for posting in (job, *copies) if posting.status != "closed"]
            boards = {posting.source_id for posting in still} - searches
            # A posting belongs with an open one, if there is one: beside a closed original it would
            # stand as a second card (CH-350).
            order = sorted(kept, key=lambda k: not k.is_open)
            for home in order if only is None or job.id in only else []:
                again = job.source_id == home.original.source_id
                stood_in = home.original.status == "closed" and home.is_open and still
                if (again and not stood_in) or boards & home.boards:
                    continue
                changed |= {p.id: (p.duplicate_of_id, home.original.id) for p in (job, *copies)}
                _join(session, job, home.original)
                home.boards |= boards
                home.is_open = home.is_open or bool(still)
                break
            else:
                kept.append(_Kept(job, boards, bool(still)))
    session.flush()
    return changed


#: Sources that search many companies. A job missing there says nothing about the company's board.
SEARCH_KINDS = ("themuse",)
#: A job from a search (partial) source closes after this many days without being seen.
PARTIAL_CLOSE_DAYS = 14
_CLOSE_AFTER = timedelta(days=PARTIAL_CLOSE_DAYS)
#: After this many days without a fetch, those days start over: a job nobody looked for is not
#: missing. A weekly run is no break.
BREAK_DAYS = 8
#: Where a source's `config` keeps when it was first fetched again after a break.
LOOKING_SINCE_KEY = "looking_since"


def _looking_since(source: Source, now: datetime) -> datetime | None:
    """Return when Career Hub last started looking at `source` again, or None for no break (CH-315).

    A Mac that was off for two weeks must not close every job a first, cut-off listing leaves out.
    """
    last = source.last_fetched_at
    saved = (source.config or {}).get(LOOKING_SINCE_KEY)
    since = datetime.fromisoformat(saved) if saved else None
    # While those days are being counted, another gap doesn't start them over: with a run every
    # 10 days, an ended job would stay for ever.
    # A gap as long as the count itself is a new break.
    counting = (
        last is not None
        and since is not None
        and last - since < _CLOSE_AFTER
        and now - last <= _CLOSE_AFTER
    )
    if last is not None and now - last > timedelta(days=BREAK_DAYS) and not counting:
        source.config = {**(source.config or {}), LOOKING_SINCE_KEY: now.isoformat()}
        return now
    return since


def _user_zone() -> tzinfo:
    """Return the user's timezone, or UTC if the settings file can't be read."""
    try:
        return ZoneInfo(load_settings().timezone)
    except SettingsError:
        return UTC


def store_jobs(
    session: Session,
    source: Source,
    jobs: list[NormalizedJob],
    now: datetime | None = None,
    partial: bool = False,
    close_missing: bool = True,
    aliases: Mapping[str, str] | None = None,
    still_listed: Collection[str] = (),
) -> IngestReport:
    """Save a listing from `source`. Safe to repeat: a rerun adds no duplicates.

    Normally the listing is complete, so a job missing from it is closed. With `partial=True` (a
    search API that never lists everything, ADR-0011), nothing is closed because it is missing;
    a job closes only after `PARTIAL_CLOSE_DAYS` days of looking without seeing it, or at once when
    the company's own board has closed it (CH-296). With
    `close_missing=False` (jobs the user added by hand) nothing is ever closed by a listing.
    `still_listed` are ids the source lists but whose postings could not be read: those jobs keep
    what was saved and count as seen.
    """
    now = now or utcnow()
    zone = _user_zone()
    existing = {
        job.external_id: job
        for job in session.scalars(select(Job).where(Job.source_id == source.id))
    }
    new = seen_again = reopened = duplicates = 0
    listed: set[str] = set()
    # Only a company's own board can speak for a job the user added by link (ADR-0034).
    # Also when a record of its listing couldn't be read, or the job comes back as new (CH-350).
    own_board = source.kind not in (*SEARCH_KINDS, "manual")
    here = {item.external_id for item in jobs} | set(still_listed)
    if not close_missing or (own_board and partial):
        # A cut-off listing: what is missing from it has not ended.
        here |= {i for i, job in existing.items() if job.status != "closed"}
    # With a record missing, a title seen once may be there twice: the pasted job could be
    # tied to the wrong one, and close with it.
    whole = close_missing and not still_listed
    by_role = _added_without_a_place(session, jobs) if own_board and whole else {}
    by_link = _added_by_link(session, here) if own_board else {}
    # Postings the user added by link go first: each finds its own copy there, so that another
    # opening with the same title doesn't take it, or the job it is linked to (CH-280).
    added = _ids_added_by_link(session) if own_board else set()
    for item in sorted(jobs, key=lambda item: item.external_id not in added):
        if item.external_id in listed:
            continue  # a source (a search spanning pages) listed the same posting twice
        listed.add(item.external_id)
        job = existing.get(item.external_id)
        if job is not None:
            reopened += job.status == "closed"
            seen_again += job.status != "closed"
            job.title, job.url, job.location = item.title, item.url, item.location
            job.raw_text, job.raw_payload = item.raw_text, item.raw_payload
            job.posted_on = stated_date(item.raw_payload, zone)
            job.last_seen_at = now
            if job.status == "closed":
                job.status = "new"
            continue
        company = _company(session, item.company_name, aliases)
        # From the company's name, not the posting's: after a merge a source still says the old one,
        # and its copy would not be recognized (CH-280).
        key = dedupe_key(company.name, item.title, item.location, aliases)
        mine = by_link.get(item.external_id)
        if mine is not None and mine.url == item.url:
            # The user added this very posting by link. Its company was guessed from the address, so
            # the board's name replaces it, and the two are found to be one job below.
            mine.company, mine.dedupe_key = company, key
        else:
            mine = None
        original = _original(session, key, source, here) or by_role.get(
            (company.id, squash(item.title))
        )
        if mine is not None and original is not mine:
            if original is None:
                original = mine
            else:  # a search site had the job first: all three are one (CH-280)
                _join(session, mine, original)
        job = Job(
            company=company,
            source_id=source.id,
            external_id=item.external_id,
            title=item.title,
            url=item.url,
            location=item.location,
            raw_text=item.raw_text,
            raw_payload=item.raw_payload,
            posted_on=stated_date(item.raw_payload, zone),
            first_seen_at=now,
            last_seen_at=now,
            dedupe_key=key,
            duplicate_of_id=original.id if original else None,
        )
        session.add(job)
        new += 1
        duplicates += original is not None
    gone: list[int] = []
    cutoff = now - _CLOSE_AFTER
    since = _looking_since(source, now)
    looked_long_enough = since is None or since <= cutoff
    ended = _ended_at_the_company(session, source) if source.kind in SEARCH_KINDS else set()
    for external_id, job in existing.items():
        if external_id in still_listed and job.status != "closed":
            job.last_seen_at = now
            continue
        if not close_missing or external_id in listed or job.status == "closed":
            continue
        unseen = looked_long_enough and job.last_seen_at <= cutoff
        if not partial or unseen or job.id in ended:
            job.status = "closed"
            gone.append(job.id)
    closed = len(gone)
    if own_board:
        closed += _close_added_by_hand(session, gone)
    session.commit()
    suggest_merges(session)
    return IngestReport(new, seen_again, reopened, closed, duplicates)


def ended_at_the_company(session: Session, jobs: Sequence[Job]) -> set[int]:
    """Return the ids of `jobs` that only a search site lists, after the company took them down."""
    searches = session.scalars(select(Source).where(Source.kind.in_(SEARCH_KINDS))).all()
    ids = {job.id for job in jobs if job.source_id in {search.id for search in searches}}
    if not ids:
        return set()
    return ids & {
        job_id for search in searches for job_id in _ended_at_the_company(session, search)
    }


def _ended_at_the_company(session: Session, search: Source) -> set[int]:
    """Return the postings at a search site whose company, on a board the user follows, closed them.

    A posting that another followed board still has open is not one of them.
    """
    session.flush()
    boards = select(Source.id).where(
        Source.kind.not_in((*SEARCH_KINDS, "manual")), Source.status == "approved"
    )
    found = {True: set[int](), False: set[int]()}
    board, copy = aliased(Job), aliased(Job)
    for link in (
        board.id == copy.duplicate_of_id,
        board.duplicate_of_id == copy.id,
        board.duplicate_of_id == copy.duplicate_of_id,
    ):
        for job_id, closed in session.execute(
            select(copy.id, board.status == "closed").where(
                link, copy.source_id == search.id, board.source_id.in_(boards)
            )
        ):
            found[bool(closed)].add(job_id)
    return found[True] - found[False]


def _original(session: Session, key: str, source: Source, here: Collection[str]) -> Job | None:
    """Return the posting that a new one at `source` is a copy of, if there is one.

    It is found through any other source's posting with the same key. `here` are the ids `source`
    lists now: while its own earlier posting of the job is among them, the new one is a second
    opening and no copy (a search site repeats itself, so there it is a copy). When that earlier
    posting is gone but another source's copy still stands in for it, the new one joins those
    copies, so that one of them is shown. Links always lead to the original, never to a copy.

    Each listed posting of `source` takes a different original, so two openings on a board pair up
    with two on a search site. Open postings are tried first: a repost that a search site showed
    before the board belongs with that new copy, not with the one that ended (CH-345).
    """
    matches = session.scalars(
        select(Job)
        .where(Job.dedupe_key == key, Job.source_id != source.id)
        .order_by(
            Job.status == "closed", Job.duplicate_of_id.is_not(None), Job.first_seen_at, Job.id
        )
    ).all()
    ended_there: Job | None = None
    for match in matches:
        original = session.get(Job, match.duplicate_of_id) if match.duplicate_of_id else match
        assert original is not None  # rows are never deleted
        if source.kind in SEARCH_KINDS and original.source_id != source.id:
            if original.status != "closed" or match.status != "closed":
                return original
            ended_there = ended_there or original  # the board may have posted it again (CH-329)
            continue
        copies = select(Job).where(Job.duplicate_of_id == original.id, Job.source_id == source.id)
        if any(
            copy.dedupe_key == key and copy.status != "closed" and copy.external_id in here
            for copy in session.scalars(copies)
        ):
            continue
        if original.source_id == source.id:
            ended = original.status == "closed" or original.external_id not in here
            if not (ended and match.status != "closed"):
                continue
        return original
    return ended_there


def _join(session: Session, job: Job, original: Job) -> None:
    """Make `job`, and any posting linked to it, copies of `original`."""
    for copy in session.scalars(select(Job).where(Job.duplicate_of_id == job.id)):
        copy.duplicate_of_id = original.id
    job.duplicate_of_id = original.id


def _added_by_link(session: Session, ids: Collection[str]) -> dict[str, Job]:
    """Return the open jobs the user added by link whose posting id is one of `ids`."""
    rows = session.scalars(
        select(Job).where(
            Job.source_id.in_(_by_hand(session)),
            Job.status != "closed",
            Job.duplicate_of_id.is_(None),
        )
    )
    return {job.external_id: job for job in rows if job.external_id in ids}


def _by_hand(session: Session) -> list[int]:
    """Return the sources of the jobs the user added.

    Looked up first: joined, SQLite read every job there is, twice for each board (CH-331).
    """
    return list(session.scalars(select(Source.id).where(Source.kind == "manual")))


def _ids_added_by_link(session: Session) -> set[str]:
    """Return the posting ids of the open jobs the user added, also those linked to another."""
    rows = session.scalars(
        select(Job.external_id).where(Job.source_id.in_(_by_hand(session)), Job.status != "closed")
    )
    return {external_id for external_id in rows if external_id}


def _added_without_a_place(
    session: Session, listing: Sequence[NormalizedJob]
) -> dict[tuple[int, str], Job]:
    """Return the open jobs added from pasted text, by company and title.

    Pasted text has no location, so its `dedupe_key` never matches the board's posting. Company and
    title are enough when the listing has one posting with that title; with several, there is no
    telling which one the user meant, so they are left apart.
    """
    titles = Counter(squash(item.title) for item in listing)
    rows = session.scalars(
        select(Job)
        .where(
            Job.source_id.in_(_by_hand(session)),
            Job.status != "closed",
            Job.duplicate_of_id.is_(None),
            Job.location.is_(None),
        )
        .order_by(Job.id.desc())  # so the earliest is the one kept
    )
    return {
        (job.company_id, squash(job.title)): job for job in rows if titles[squash(job.title)] == 1
    }


def _close_added_by_hand(session: Session, gone: Sequence[int]) -> int:
    """Close the jobs added by link when the company's own posting of them has closed.

    `gone` are the board's postings that just closed. A job whose other posting on the board is
    still open stays open.
    """
    session.flush()
    originals = select(Job.duplicate_of_id).where(
        Job.id.in_(gone), Job.duplicate_of_id.is_not(None)
    )
    copy, board = aliased(Job), aliased(Source)

    def still_listed(original: Any) -> ColumnElement[bool]:
        """Say whether a company's board still lists a copy of `original`."""
        return (
            select(copy.id)
            .join(board, board.id == copy.source_id)
            .where(
                copy.duplicate_of_id == original,
                copy.status != "closed",
                board.kind.not_in(SEARCH_KINDS),
                board.kind != "manual",
            )
            .exists()
        )

    found = session.scalars(
        select(Job)
        .join(Source, Source.id == Job.source_id)
        .where(
            Source.kind == "manual",
            Job.status != "closed",
            or_(
                Job.duplicate_of_id.in_(gone),
                Job.id.in_(originals) & ~still_listed(Job.id),
                # Both are copies of a search site's posting.
                Job.duplicate_of_id.in_(originals) & ~still_listed(Job.duplicate_of_id),
            ),
        )
    ).all()
    for job in found:
        job.status = "closed"
    return len(found)


def _company(session: Session, name: str, aliases: Mapping[str, str] | None = None) -> Company:
    """Return the company called `name`, creating it if needed (matched by company key)."""
    company = get_or_create_company(session, name, aliases)
    if company is None:  # a posting with a blank company name
        company = get_or_create_company(session, "unknown company")
    assert company is not None
    return company


def first_listed(session: Session, jobs: Sequence[Job]) -> dict[int, datetime]:
    """Return when each reposted job was first listed before, by job id (CH-244).

    A repost is the same company, title, and place under a new id at the same source, after the
    earlier posting closed. Two open postings with the same title are two openings, not a repost.
    Titles are compared as they are now; `dedupe_key` keeps the title a posting first had.
    """

    def role(source: int, company: int, title: str, place: str | None) -> tuple[int, int, str, str]:
        return source, company, squash(title), first_place(place)

    earlier: dict[tuple[int, int, str, str], list[tuple[datetime, datetime]]] = {}
    closed = select(
        Job.source_id, Job.company_id, Job.title, Job.location, Job.first_seen_at, Job.last_seen_at
    ).where(
        Job.status == "closed",
        # Not by source as well: SQLite would then read every row of a big source.
        Job.company_id.in_({job.company_id for job in jobs}),
    )
    for source, company, title, place, first, last in session.execute(closed):
        earlier.setdefault(role(source, company, title, place), []).append((first, last))
    found = {}
    for job in jobs:
        same = earlier.get(role(job.source_id, job.company_id, job.title, job.location), [])
        before = [first for first, last in same if last < job.first_seen_at]
        if before:
            found[job.id] = min(before)
    return found


def stopped_sources() -> Select[int]:
    """Return a query for the ids of sources the user stopped using or rejected."""
    return select(Source.id).where(Source.status.in_(("disabled", "rejected")))


def only_visible_copies[Q](query: Q) -> Q:
    """Limit a query on `Job` to one copy of each job.

    A posting linked to an earlier one from another source (`duplicate_of_id`) is hidden, unless
    that original has closed: then the copy is the only open one and must stay visible. A search
    site's copy doesn't stand in while the company's own board lists the same role in another
    posting, which is on its own card: search sites are slow to notice that one ended (CH-345).
    Nor does the search site's posting keep its card in that case when it was the first one seen,
    unless the user tracks it (CH-360).

    A posting from a source the user stopped using counts as closed, because nothing checks it any
    more; it is back when the source is approved again. One in the Tracker stays (CH-261).
    """
    stopped = stopped_sources()
    tracked = select(Application.job_id)
    searches = select(Source.id).where(Source.kind.in_(SEARCH_KINDS))

    def is_open(posting: Any) -> Any:
        return and_(
            posting.status != "closed",
            or_(posting.source_id.not_in(stopped), posting.id.in_(tracked)),
        )

    original = aliased(Job)
    select_query: Any = query  # SQLAlchemy's Select is generic over its columns

    def replaced(copy: Any) -> Any:
        """Say whether the board of `original` lists the role only in postings with their own card.

        If it posted the job again and that repost is a copy of `original` too, `copy` stands for
        that one, and keeps its card.
        """
        other, others_original, repost = aliased(Job), aliased(Job), aliased(Job)
        before = aliased(Job)
        # An open copy of the same original that is older than `other` is the one that stands in.
        older = (
            select(before.id)
            .where(
                before.duplicate_of_id == other.duplicate_of_id,
                before.id < other.id,
                is_open(before),
            )
            .correlate(other)
            .exists()
        )
        paired = (
            select(repost.id)
            .where(
                repost.duplicate_of_id == original.id,
                repost.source_id == original.source_id,
                is_open(repost),
            )
            .correlate(original)
            .exists()
        )
        shown_elsewhere = (
            select(other.id)
            .outerjoin(others_original, others_original.id == other.duplicate_of_id)
            .where(
                other.dedupe_key == original.dedupe_key,
                other.source_id == original.source_id,
                other.id != original.id,
                is_open(other),
                # Only if it, or the posting it is a copy of, is sure to be shown.
                or_(other.duplicate_of_id.is_(None), is_open(others_original), ~older),
            )
            .correlate(original)
            .exists()
        )
        return and_(
            copy.source_id.in_(searches),
            original.source_id.not_in(searches),
            shown_elsewhere,
            ~paired,
        )

    def outlived(first: Any) -> Any:
        """Say whether a search site's posting stands for an opening its company's board closed.

        `first` is the posting the board's own is linked to: this one, or the one it is a copy of.
        """
        ended, still, second = aliased(Job), aliased(Job), aliased(Job)
        seconds_original = aliased(Job)
        on_the_board = (  # a posting of this opening that its company's board still lists
            select(still.id)
            .where(
                still.duplicate_of_id == first.id,
                still.source_id.not_in(searches),
                is_open(still),
            )
            .correlate(first)
            .exists()
        )
        only_second_left = (  # the board closed its posting of this one, and has another opening
            select(ended.id)
            .join(second, second.source_id == ended.source_id)
            .outerjoin(seconds_original, seconds_original.id == second.duplicate_of_id)
            .where(
                ended.duplicate_of_id == first.id,
                ended.status == "closed",
                ended.source_id.not_in(searches),
                second.dedupe_key == first.dedupe_key,
                is_open(second),
                # Only if that one has a card: its own, or another search posting's (CH-361).
                or_(
                    second.duplicate_of_id.is_(None),
                    and_(seconds_original.id != first.id, is_open(seconds_original)),
                ),
            )
            .correlate(first)
            .exists()
        )
        return and_(
            Job.source_id.in_(searches),
            first.source_id.in_(searches),
            Job.id.not_in(tracked),
            only_second_left,
            ~on_the_board,
        )

    sibling = aliased(Job)
    older_open_copy = (
        select(sibling.id)
        .where(
            sibling.duplicate_of_id == Job.duplicate_of_id,
            sibling.id < Job.id,
            is_open(sibling),
            ~replaced(sibling),
        )
        .correlate(Job, original)
        .exists()
    )
    visible = select_query.outerjoin(original, original.id == Job.duplicate_of_id).where(
        or_(
            and_(Job.duplicate_of_id.is_(None), ~outlived(Job)),
            and_(  # one stands in
                ~is_open(original), ~older_open_copy, ~replaced(Job), ~outlived(original)
            ),
            # Both listed by the company's own board: the first one came back, so two openings.
            and_(
                is_open(original),
                original.source_id == Job.source_id,
                Job.source_id.not_in(searches),
            ),
        ),
        or_(Job.source_id.not_in(stopped), Job.id.in_(tracked)),
    )
    return cast(Q, visible)
