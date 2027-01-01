"""What every job-source adapter shares: the fetch error and the fetch-and-store routine.

An adapter provides `fetch(source, client) -> list[NormalizedJob]` (the complete current listing of
one approved source). `ingest_source` runs it, stores the result, and keeps the source's health:

- a failed fetch raises `FetchError`, changes nothing, and marks the source `failing`;
- an empty listing for a source that had open jobs is either a glitch or a company that really
  closed everything (CH-103). Up to 3 open jobs are checked one by one where the system has a
  per-job address (`check_gone`): if all of them answer "not found" the closures are real and every
  job is closed; if any is still there, or a check fails, it is a glitch (jobs stay open, source
  `failing`). Systems with no per-job address rely on the backstop: after
  `empty_listing_backstop_nights` empty nights in a row the jobs are closed anyway and the nightly
  summary says so. Any non-empty listing resets the count. Only one empty listing per calendar day
  counts, and a job the system says is still listed never counts toward the backstop;
- a listing that is not empty but drops more than `listing_drop_share` of the open jobs on a board
  with at least `MIN_JOBS_FOR_DROP` of them may be cut off or paged (CH-132). Up to 3 of the missing
  jobs are checked one by one; unless all answer "not found", nothing is closed for being missing
  on this run (it is stored like a partial listing: a job closes only after it stays unseen for
  `PARTIAL_CLOSE_DAYS`) and the summary says so;
- a posting that can't be read (no title, say) is skipped and counted in the summary; the rest are
  stored. A job we already have whose posting became unreadable stays open; if a skipped posting has
  no id either, nothing is closed for being missing on that run (CH-229).
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.localtime import user_day
from careerhub.core.models import Job, Source, utcnow
from careerhub.core.settings import load_settings
from careerhub.modules.jobs.store import IngestReport, NormalizedJob, store_jobs

Fetcher = Callable[[Source, httpx.Client | None], list[NormalizedJob]]
#: Asks the source about one job: True = not found, False = still there, None = couldn't tell.
GoneCheck = Callable[[Source, Job, httpx.Client | None], bool | None]
#: How many open jobs are checked one by one when a board suddenly lists nothing.
SPOT_CHECKS = 3
#: A board needs at least this many open jobs before a drop in its listing is treated as suspicious.
MIN_JOBS_FOR_DROP = 4
STREAK_KEY = "empty_streak"
STREAK_DATE_KEY = "empty_streak_date"
_STREAK_KEYS = (STREAK_KEY, STREAK_DATE_KEY)


class FetchError(Exception):
    """A source couldn't be read. The message has no response content.

    `retryable` is True for trouble that may pass by itself (the network, a 5xx, a 429); a 4xx, a
    bad config, or an unexpected reply is not retried.
    """

    def __init__(self, message: str, retryable: bool = False) -> None:
        """Create the error; `retryable` says whether trying again can help."""
        super().__init__(message)
        self.retryable = retryable


class Listing(list[NormalizedJob]):
    """The jobs of one fetch, and the records that were skipped because they were unreadable."""

    def __init__(self) -> None:
        """Start empty."""
        super().__init__()
        self.skipped = 0
        #: Ids of the skipped records that have one: those postings are still listed.
        self.unread_ids: set[str] = set()


#: Longer than any real title or list of offices: a broken feed must not fill a prompt (CH-326).
MAX_TITLE, MAX_LOCATION = 500, 2_000


def clean_posting(job: NormalizedJob) -> NormalizedJob:
    """Return `job` ready to store, or raise `TypeError` if it lacks what every job needs.

    Sources sometimes send null or a number where text belongs, or half an emoji (a lone
    surrogate), which the database can't store and which used to end the whole run (CH-229). A title
    is one line, so it can't pass for a part of a prompt, and a location one line of places.
    """

    def text(value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise TypeError("a posting is missing its title, address, company, or id")
        return value.encode("utf-8", "replace").decode("utf-8")

    def optional(value: object) -> str | None:
        return text(value) if isinstance(value, str) and value.strip() else None

    def places(value: str | None) -> str | None:
        # "Boston,\nMA" is one place on two lines. "Boston, MA,\nNew York, NY" is a list.
        whole = re.sub(
            r"(?m)^([^,\n]+),[ \t]*\r?\n[ \t]*(?=[A-Z]{2}[ \t\r]*$)", r"\1, ", value or ""
        )
        lines = [" ".join(line.split()).rstrip(" ,") for line in whole.splitlines()]
        return "; ".join(line for line in lines if line)[:MAX_LOCATION] or None

    if job.external_id == "None":  # str(None): the record's id was null
        raise TypeError("a posting has no id")
    return replace(
        job,
        company_name=" ".join(text(job.company_name).split())[:MAX_TITLE],
        external_id=text(job.external_id),
        title=" ".join(text(job.title).split())[:MAX_TITLE],
        url=text(job.url),
        location=places(optional(job.location)),
        raw_text=optional(job.raw_text),
    )


def read_listing(records: object, normalize: Callable[[Any], NormalizedJob]) -> Listing:
    """Turn a source's records into jobs, leaving out (and counting) the ones that can't be read.

    One bad posting must not cost the company's others. Raises `TypeError` when `records` isn't a
    list, or when none of its records can be read: then the format itself has changed.
    """
    if not isinstance(records, list):
        raise TypeError("the listing is not a list")
    jobs = Listing()
    for record in records:
        try:
            jobs.append(clean_posting(normalize(record)))
        except (KeyError, TypeError, AttributeError, ValueError):
            jobs.skipped += 1
            given = record.get("id") if isinstance(record, dict) else None
            if isinstance(given, str | int) and not isinstance(given, bool) and str(given).strip():
                jobs.unread_ids.add(str(given).strip())
    if jobs.skipped and not jobs:
        raise TypeError("no posting in the listing could be read")
    return jobs


def retryable_status(code: int) -> bool:
    """Say whether an HTTP status is worth trying again (server trouble or rate limiting)."""
    return code >= 500 or code == 429


#: Seconds to wait before the first retry; each further retry waits twice as long.
RETRY_WAIT_SECONDS = 5.0


def ingest_source(
    session: Session,
    source: Source,
    fetch: Fetcher,
    label: str,
    client: httpx.Client | None = None,
    partial: bool = False,
    check_gone: GoneCheck | None = None,
    backstop_nights: int | None = None,
    aliases: Mapping[str, str] | None = None,
    retries: int | None = None,
    sleep: Callable[[float], None] | None = None,
) -> IngestReport:
    """Fetch and store one approved source, recording the fetch time and the source's health.

    `partial` is for search sources that never list everything: their jobs are not closed for being
    missing, and an empty result is normal rather than a glitch.
    """
    attempts = (load_settings().source_retries if retries is None else retries) + 1
    try:
        jobs = _fetch_with_retries(fetch, source, client, attempts, sleep or time.sleep)
    except FetchError:
        if source.status == "approved":
            source.health = "failing"
            session.commit()
        raise
    note = None
    if not partial and not jobs and _has_open_jobs(session, source):
        note = _settle_empty_listing(session, source, label, client, check_gone, backstop_nights)
    elif source.config.get(STREAK_KEY):
        source.config = {k: v for k, v in source.config.items() if k not in _STREAK_KEYS}
        session.commit()  # or the checks below would wait for the board with the database locked
    skipped = jobs.skipped if isinstance(jobs, Listing) else 0
    unread_ids = jobs.unread_ids if isinstance(jobs, Listing) else set()
    # A skipped posting with no id may be any job we already have, so nothing counts as missing.
    unknown = skipped > len(unread_ids)
    partial = partial or unknown
    if not partial and jobs:
        listed = {job.external_id for job in jobs} | unread_ids
        note = _check_sharp_drop(session, source, listed, client, check_gone)
        partial = note is not None  # unconfirmed: close nothing just for being missing
    if skipped:
        unread = f"{source.name}: {skipped} posting(s) could not be read and were skipped"
        note = f"{note}; {unread}" if note else unread
    report = store_jobs(
        session,
        source,
        jobs,
        partial=partial,
        close_missing=not unknown,
        aliases=aliases,
        still_listed=unread_ids,
    )
    source.health = "ok"
    source.last_fetched_at = utcnow()
    session.commit()
    return replace(report, note=note) if note else report


def _fetch_with_retries(
    fetch: Fetcher,
    source: Source,
    client: httpx.Client | None,
    attempts: int,
    sleep: Callable[[float], None],
) -> list[NormalizedJob]:
    """Fetch, trying again after a pause (5 s, then 10 s...) while the trouble is retryable."""
    wait = RETRY_WAIT_SECONDS
    for attempt in range(1, attempts + 1):
        try:
            return fetch(source, client)
        except FetchError as error:
            if not error.retryable or attempt == attempts:
                raise
            sleep(wait)
            wait *= 2
    raise AssertionError("unreachable")  # the loop always returns or raises


def _settle_empty_listing(
    session: Session,
    source: Source,
    label: str,
    client: httpx.Client | None,
    check_gone: GoneCheck | None,
    backstop_nights: int | None,
) -> str:
    """Decide whether an empty listing means everything closed; return the note, or raise.

    Raises `FetchError` (after marking the source failing) when it looks like a glitch.
    """
    open_jobs = list(
        session.scalars(
            select(Job).where(Job.source_id == source.id, Job.status != "closed").order_by(Job.id)
        )
    )
    count = len(open_jobs)
    answers = (
        [check_gone(source, job, client) for job in open_jobs[:SPOT_CHECKS]] if check_gone else []
    )
    if answers and all(answer is True for answer in answers):
        _reset_streak(source)
        return f"{source.name}: all {count} jobs closed"
    still_there = any(answer is False for answer in answers)
    streak = int(source.config.get(STREAK_KEY, "0"))
    today = user_day(utcnow()).isoformat()  # an evening run is not the next day
    # A job the system says is still listed means this is a glitch, never a closure; and only one
    # empty listing per calendar day counts, so repeated manual runs are not "three nights".
    if not still_there and source.config.get(STREAK_DATE_KEY) != today:
        streak += 1
    nights = backstop_nights or load_settings().empty_listing_backstop_nights
    if streak >= nights and not still_there:
        _reset_streak(source)
        return f"{source.name}: no jobs for {streak} nights in a row, so {count} jobs were closed"
    source.config = {**source.config, STREAK_KEY: str(streak), STREAK_DATE_KEY: today}
    source.health = "failing"
    session.commit()
    raise FetchError(f"{label} listed no jobs for a board that had open jobs; kept them.")


def _check_sharp_drop(
    session: Session,
    source: Source,
    listed: set[str],
    client: httpx.Client | None,
    check_gone: GoneCheck | None,
) -> str | None:
    """Return a note when the listing lost so many open jobs that it may be cut off, else None.

    None also means "the missing jobs were checked and are really gone", so they close as usual.
    """
    open_jobs = list(
        session.scalars(
            select(Job).where(Job.source_id == source.id, Job.status != "closed").order_by(Job.id)
        )
    )
    missing = [job for job in open_jobs if job.external_id not in listed]
    if len(open_jobs) < MIN_JOBS_FOR_DROP or not missing:
        return None
    if len(missing) / len(open_jobs) <= load_settings().listing_drop_share:
        return None
    answers = [check_gone(source, job, client) for job in _spread(missing)] if check_gone else []
    if answers and all(answer is True for answer in answers):
        return None
    still_listed = len(open_jobs) - len(missing)
    return (
        f"{source.name}: the listing dropped from {len(open_jobs)} to {still_listed} open jobs, "
        f"so {len(missing)} were kept open until they stay missing"
    )


def _spread(jobs: list[Job]) -> list[Job]:
    """Pick up to `SPOT_CHECKS` jobs spread across the list (oldest, middle, newest).

    Checking only the oldest missing jobs would be biased: they are the likeliest to be really gone,
    and a cut-off listing would then close newer jobs that are still open.
    """
    if len(jobs) <= SPOT_CHECKS:
        return jobs
    last = len(jobs) - 1
    return [jobs[round(i * last / (SPOT_CHECKS - 1))] for i in range(SPOT_CHECKS)]


def _reset_streak(source: Source) -> None:
    source.config = {k: v for k, v in source.config.items() if k not in _STREAK_KEYS}


def _has_open_jobs(session: Session, source: Source) -> bool:
    """Say whether `source` has any job not yet closed."""
    return (
        session.scalars(
            select(Job.id).where(Job.source_id == source.id, Job.status != "closed").limit(1)
        ).first()
        is not None
    )
