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
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any, cast
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, aliased

from careerhub.core.companies import get_or_create_company, suggest_merges
from careerhub.core.models import Application, Company, Job, Source, utcnow
from careerhub.core.names import company_key
from careerhub.core.settings import SettingsError, load_settings
from careerhub.modules.jobs.age import stated_date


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


def squash(text: str | None) -> str:
    """Lowercase and collapse spacing and punctuation so trivial differences don't matter."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def dedupe_key(
    company_name: str,
    title: str,
    location: str | None,
    aliases: Mapping[str, str] | None = None,
) -> str:
    """Return the hash that two postings of the same job share, whatever their source."""
    parts = "|".join((company_key(company_name, aliases), squash(title), squash(location)))
    return hashlib.sha256(parts.encode()).hexdigest()


def link_duplicates(session: Session, keys: Sequence[str]) -> None:
    """Link postings that share a duplicate key across sources to the earliest one (CH-154).

    Used after a company merge, when postings that were different companies' become one job.
    A posting already linked, and postings from the same source, are left alone.
    """
    for key in set(keys):
        rows = list(
            session.scalars(
                select(Job).where(Job.dedupe_key == key).order_by(Job.first_seen_at, Job.id)
            )
        )
        originals = [job for job in rows if job.duplicate_of_id is None]
        if not originals:
            continue
        original = originals[0]
        for job in originals[1:]:
            if job.source_id != original.source_id:
                job.duplicate_of_id = original.id
    session.flush()


#: A job from a search (partial) source closes after this many days without being seen.
PARTIAL_CLOSE_DAYS = 14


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
    a job closes only after `PARTIAL_CLOSE_DAYS` days without being seen again. With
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
    # A company's own full listing takes over from a job the user added by link (ADR-0034).
    complete = not partial and close_missing
    added_by_hand = _open_jobs_added_by_hand(session) if complete else []
    takeovers: list[tuple[Job, Job]] = []
    for item in jobs:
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
        key = dedupe_key(item.company_name, item.title, item.location, aliases)
        company = _company(session, item.company_name, aliases)
        by_hand = _pop_match(added_by_hand, key, company.id, item.title)
        original = None if by_hand else _original(session, key, source.id)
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
        if by_hand:
            takeovers.append((by_hand, job))
        new += 1
        duplicates += original is not None or by_hand is not None
    _take_over(session, takeovers)
    gone: list[int] = []
    cutoff = now - timedelta(days=PARTIAL_CLOSE_DAYS)
    for external_id, job in existing.items():
        if external_id in still_listed and job.status != "closed":
            job.last_seen_at = now
            continue
        if not close_missing or external_id in listed or job.status == "closed":
            continue
        if not partial or job.last_seen_at <= cutoff:
            job.status = "closed"
            gone.append(job.id)
    closed = len(gone)
    if not partial:
        closed += _close_added_by_hand(session, gone)
    session.commit()
    suggest_merges(session)
    return IngestReport(new, seen_again, reopened, closed, duplicates)


def _original(session: Session, key: str, source_id: int) -> Job | None:
    """Return the posting at another source that a new one is a copy of, if there is one.

    That is the earliest original. Failing that, it is an open copy: one that stands in for this
    source's own earlier posting, which has closed (a repost that a search site also lists).
    """
    same_job = select(Job).where(Job.dedupe_key == key, Job.source_id != source_id)
    earliest = same_job.order_by(Job.first_seen_at, Job.id)
    return (
        session.scalars(earliest.where(Job.duplicate_of_id.is_(None))).first()
        or session.scalars(earliest.where(Job.status != "closed")).first()
    )


def _open_jobs_added_by_hand(session: Session) -> list[Job]:
    """Return the open jobs the user added by link that are not a copy of another posting."""
    return list(
        session.scalars(
            select(Job)
            .join(Source, Source.id == Job.source_id)
            .where(Source.kind == "manual", Job.status != "closed", Job.duplicate_of_id.is_(None))
            .order_by(Job.id)
        )
    )


def _pop_match(jobs: list[Job], key: str, company_id: int, title: str) -> Job | None:
    """Take the job that is the same as a new posting out of `jobs`, or return None.

    A job added from pasted text has no location, so company and title are enough then.
    """
    for job in jobs:
        no_place = not job.location and job.company_id == company_id
        if job.dedupe_key == key or (no_place and squash(job.title) == squash(title)):
            jobs.remove(job)
            return job
    return None


def _take_over(session: Session, pairs: list[tuple[Job, Job]]) -> None:
    """Make each job added by hand a copy of the company's own posting, which can close."""
    session.flush()  # so the new postings have their ids
    for by_hand, posting in pairs:
        by_hand.duplicate_of_id = posting.id


def _close_added_by_hand(session: Session, gone: list[int]) -> int:
    """Close the jobs added by hand whose posting on the company's own board just closed."""
    session.flush()
    originals = select(Job.duplicate_of_id).where(
        Job.id.in_(gone), Job.duplicate_of_id.is_not(None)
    )
    found = session.scalars(
        select(Job)
        .join(Source, Source.id == Job.source_id)
        .where(
            Source.kind == "manual",
            Job.status != "closed",
            or_(Job.duplicate_of_id.in_(gone), Job.id.in_(originals)),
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
        return source, company, squash(title), squash(place)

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


def only_visible_copies[Q](query: Q) -> Q:
    """Limit a query on `Job` to one copy of each job.

    A posting linked to an earlier one from another source (`duplicate_of_id`) is hidden, unless
    that original has closed: then the copy is the only open one and must stay visible.

    A posting from a source the user stopped using counts as closed, because nothing checks it any
    more; it is back when the source is approved again. One in the Tracker stays (CH-261).
    """
    stopped = select(Source.id).where(Source.status.in_(("disabled", "rejected")))
    tracked = select(Application.job_id)

    def is_open(posting: Any) -> Any:
        return and_(
            posting.status != "closed",
            or_(posting.source_id.not_in(stopped), posting.id.in_(tracked)),
        )

    original = aliased(Job)
    select_query: Any = query  # SQLAlchemy's Select is generic over its columns
    sibling = aliased(Job)
    older_open_copy = (
        select(sibling.id)
        .where(
            sibling.duplicate_of_id == Job.duplicate_of_id,
            sibling.id < Job.id,
            is_open(sibling),
        )
        .exists()
    )
    visible = select_query.outerjoin(original, original.id == Job.duplicate_of_id).where(
        or_(
            Job.duplicate_of_id.is_(None),
            and_(~is_open(original), ~older_open_copy),  # one copy stands in
        ),
        or_(Job.source_id.not_in(stopped), Job.id.in_(tracked)),
    )
    return cast(Q, visible)
