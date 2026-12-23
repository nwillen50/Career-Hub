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
from sqlalchemy.orm import Session, aliased, joinedload

from careerhub.core.companies import get_or_create_company, suggest_merges
from careerhub.core.models import Company, Job, Source, utcnow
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


def _squash(text: str | None) -> str:
    """Lowercase and collapse spacing and punctuation so trivial differences don't matter."""
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def dedupe_key(
    company_name: str,
    title: str,
    location: str | None,
    aliases: Mapping[str, str] | None = None,
) -> str:
    """Return the hash that two postings of the same job share, whatever their source."""
    parts = "|".join((company_key(company_name, aliases), _squash(title), _squash(location)))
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
        for job in session.scalars(
            select(Job).where(Job.source_id == source.id).options(joinedload(Job.company))
        )
    }
    new = seen_again = reopened = duplicates = 0
    listed: set[str] = set()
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
            # A retitled posting is compared by its new title from now on (CH-244). The company's
            # name is ours, not the source's: the user may have merged the two.
            key = dedupe_key(job.company.name, item.title, item.location, aliases)
            if key != job.dedupe_key:
                job.dedupe_key = key
                _relink(session, job)
            job.posted_on = stated_date(item.raw_payload, zone)
            job.last_seen_at = now
            if job.status == "closed":
                job.status = "new"
            continue
        company = _company(session, item.company_name, aliases)
        key = dedupe_key(company.name, item.title, item.location, aliases)
        original = _original(session, key, source.id)
        session.add(
            Job(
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
        )
        new += 1
        duplicates += original is not None
    closed = 0
    cutoff = now - timedelta(days=PARTIAL_CLOSE_DAYS)
    for external_id, job in existing.items():
        if external_id in still_listed and job.status != "closed":
            job.last_seen_at = now
            continue
        if not close_missing or external_id in listed or job.status == "closed":
            continue
        if not partial or job.last_seen_at <= cutoff:
            job.status = "closed"
            closed += 1
    session.commit()
    suggest_merges(session)
    return IngestReport(new, seen_again, reopened, closed, duplicates)


def _original(session: Session, key: str, source_id: int) -> Job | None:
    """Return the earliest posting with this key at another source, which copies link to."""
    return session.scalars(
        select(Job)
        .where(Job.dedupe_key == key, Job.source_id != source_id, Job.duplicate_of_id.is_(None))
        .order_by(Job.first_seen_at, Job.id)
    ).first()


def _relink(session: Session, job: Job) -> None:
    """After a posting's key changed, unlink the ones it no longer matches and link it again.

    Otherwise a posting whose title changed stays hidden behind the job it used to be a copy of.
    """
    session.flush()
    copies = list(session.scalars(select(Job).where(Job.duplicate_of_id == job.id)))
    for copy in copies:
        if copy.dedupe_key != job.dedupe_key:
            copy.duplicate_of_id = None
    linked = session.get(Job, job.duplicate_of_id) if job.duplicate_of_id else None
    if linked is not None and linked.dedupe_key == job.dedupe_key:
        return
    # A posting that others still link to stays the original, so links never form a chain.
    keeps_copies = any(copy.duplicate_of_id == job.id for copy in copies)
    original = None if keeps_copies else _original(session, job.dedupe_key, job.source_id)
    job.duplicate_of_id = original.id if original else None
    session.flush()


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
    """
    earlier: dict[tuple[int, str], list[Job]] = {}
    for old in session.scalars(
        select(Job).where(
            Job.dedupe_key.in_({job.dedupe_key for job in jobs}), Job.status == "closed"
        )
    ):
        earlier.setdefault((old.source_id, old.dedupe_key), []).append(old)
    found = {}
    for job in jobs:
        before = [
            old.first_seen_at
            for old in earlier.get((job.source_id, job.dedupe_key), [])
            if old.id != job.id and old.last_seen_at < job.first_seen_at
        ]
        if before:
            found[job.id] = min(before)
    return found


def only_visible_copies[Q](query: Q) -> Q:
    """Limit a query on `Job` to one copy of each job.

    A posting linked to an earlier one from another source (`duplicate_of_id`) is hidden, unless
    that original has closed: then the copy is the only open one and must stay visible.
    """
    original = aliased(Job)
    select_query: Any = query  # SQLAlchemy's Select is generic over its columns
    sibling = aliased(Job)
    older_open_copy = (
        select(sibling.id)
        .where(
            sibling.duplicate_of_id == Job.duplicate_of_id,
            sibling.id < Job.id,
            sibling.status != "closed",
        )
        .exists()
    )
    visible = select_query.outerjoin(original, original.id == Job.duplicate_of_id).where(
        or_(
            Job.duplicate_of_id.is_(None),
            and_(original.status == "closed", ~older_open_copy),  # one copy stands in
        )
    )
    return cast(Q, visible)
