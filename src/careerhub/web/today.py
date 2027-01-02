"""What the Today page shows (CH-139): top jobs, follow-ups due, deadlines this week, last run.

Read-only. It reuses `gather_shortlist` for the jobs (so the cards match the nightly page), adds
follow-ups from logged interactions, and the deadlines of the ranked jobs. Nothing here changes
data, and nothing is sent.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from careerhub.core.models import Application, Assessment, Interaction, Job, Person, utcnow
from careerhub.core.settings import load_settings
from careerhub.modules.jobs.applications import (
    CLOSED_STATUSES,
    TO_APPLY_STATUSES,
    open_posting,
)
from careerhub.modules.jobs.explore import current_picks
from careerhub.modules.jobs.reactions import handled_job_ids, settled_job_ids
from careerhub.modules.jobs.same_job import with_other_postings
from careerhub.modules.jobs.scoring import ranked_jobs
from careerhub.modules.jobs.store import only_visible_copies, stopped_sources
from careerhub.web.plain import first_sentence
from careerhub.web.shortlist import (
    ShortlistData,
    ShortlistEntry,
    build_entries,
    gather_shortlist,
    safe_link,
)

MAX_TOP_JOBS = 5
MAX_FOLLOW_UPS = 5
#: Section names a visitor can show one at a time (the wireframe's chips), "all" shows every one.
SECTIONS = ("all", "top", "exploration", "followups", "deadlines")


@dataclass(frozen=True)
class JobCard:
    """One job as the template needs it: the entry plus a safe link and a one-sentence reason."""

    entry: ShortlistEntry
    link: str | None
    first_sentence: str

    def __getattr__(self, name: str) -> object:
        """Let the template read the entry's fields directly (title, company, score...)."""
        return getattr(self.entry, name)


def job_cards(entries: list[ShortlistEntry]) -> list[JobCard]:
    """Build the cards for `entries`; a link is kept only if it is http or https."""
    return [JobCard(e, safe_link(e.url), first_sentence(e.explanation)) for e in entries]


@dataclass(frozen=True)
class FollowUp:
    """A follow-up that is due: who, where, what was said, and when it was due."""

    person: str
    company: str | None
    summary: str | None
    due: datetime
    overdue_days: int
    #: "person" (a logged interaction) or "application" (a follow-up date set in the Tracker).
    kind: str = "person"


@dataclass(frozen=True)
class Deadline:
    """A ranked job with an application deadline in the coming week."""

    title: str
    company: str
    when: date
    link: str | None


@dataclass(frozen=True)
class TodayData:
    """Everything the Today page shows."""

    now: datetime
    shortlist: ShortlistData
    follow_ups: list[FollowUp] = field(default_factory=list)
    more_overdue: int = 0
    #: How many of those are applications (listed in the Tracker); the rest are in Interactions.
    more_applications: int = 0
    #: True when each of those is past its day, not only due today.
    all_overdue: bool = False
    deadlines: list[Deadline] = field(default_factory=list)
    #: Today's exploration picks (at most two), each with why it is outside the usual (CH-242).
    explore: list[tuple[ShortlistEntry, str]] = field(default_factory=list)
    #: `now` in the user's timezone (the page's date and "overdue" days come from this).
    local_now: datetime | None = None
    #: True when jobs are ranked but the user has dealt with every one of them.
    all_handled: bool = False
    #: True when none is shown, and some are hidden because their source was stopped (CH-354).
    some_stopped: bool = False

    @property
    def jobs(self) -> list[ShortlistEntry]:
        """Return the top jobs shown (never more than five)."""
        return self.shortlist.entries[:MAX_TOP_JOBS]


def clean_section(value: str | None) -> str:
    """Return a valid section name, "all" for anything unknown."""
    return value if value in SECTIONS else "all"


def gather_today(session: Session, now: datetime | None = None) -> TodayData:
    """Collect the Today page's data as of `now`."""
    now = now or utcnow()
    settings = load_settings()
    zone = ZoneInfo(settings.timezone)
    local = now.astimezone(zone)  # "today" is the user's day, not the UTC day
    settled = settled_job_ids(session)
    handled = handled_job_ids(session, settled)
    shortlist = gather_shortlist(session, MAX_TOP_JOBS, now, hide=handled)
    follow_ups, more = _follow_ups(session, now, zone)
    entries_left = bool(shortlist.entries)
    shown = [entry.job_id or 0 for entry in shortlist.entries]
    picks = current_picks(session, local.date(), settings.exploration_picks, shown, handled)
    entries = build_entries(session, [(job, _assessment(session, job)) for job, _ in picks], now)
    return TodayData(
        now,
        shortlist,
        follow_ups,
        len(more),
        more_applications=sum(item.kind == "application" for item in more),
        all_overdue=all(item.overdue_days for item in more),
        deadlines=_deadlines(session, local.date(), settled),
        local_now=local,
        all_handled=not entries_left and bool(ranked_jobs(session, 1)),
        some_stopped=not entries_left and _hidden_with_their_source(session, handled),
        explore=list(zip(entries, (reason for _, reason in picks), strict=True)),
    )


def _hidden_with_their_source(session: Session, handled: Collection[int]) -> bool:
    """Say whether a source the user stopped using has ranked jobs nobody has dealt with."""
    waiting = (
        select(Job.id)
        .join(Assessment, Assessment.job_id == Job.id)
        .where(
            Assessment.filter_passed.is_(True),
            Assessment.fit_score.is_not(None),
            Job.status != "closed",
            Job.source_id.in_(stopped_sources()),
            Job.id.not_in(handled),
        )
    )
    return session.scalar(waiting.limit(1)) is not None


def _assessment(session: Session, job: Job) -> Assessment | None:
    """Return the job's assessment."""
    return session.scalars(select(Assessment).where(Assessment.job_id == job.id)).first()


def _follow_ups(
    session: Session, now: datetime, zone: ZoneInfo
) -> tuple[list[FollowUp], list[FollowUp]]:
    """Return the first few follow-ups due by today, and the others."""
    local = now.astimezone(zone)

    def overdue(due: datetime) -> int:
        return max(0, (local.date() - due.astimezone(zone).date()).days)

    end_of_today = local.replace(hour=23, minute=59, second=59, microsecond=0).astimezone(UTC)
    rows = session.execute(
        select(Interaction, Person)
        .join(Person, Person.id == Interaction.person_id)
        .where(
            Interaction.follow_up_due.is_not(None),
            Interaction.follow_up_due <= end_of_today,
            Interaction.follow_up_done.is_(False),
        )
        .order_by(Interaction.follow_up_due, Interaction.id)
    ).all()
    items: list[FollowUp] = []
    for interaction, person in rows:
        due = interaction.follow_up_due
        if due is None:  # the query keeps only follow-ups that are set
            continue
        company = person.company.name if person.company else None
        items.append(FollowUp(person.full_name, company, interaction.summary, due, overdue(due)))
    # follow-up dates set on tracked applications count too (one place for "what is due")
    applications = session.execute(
        select(Application, Job)
        .join(Job, Job.id == Application.job_id)
        .where(
            Application.follow_up_due.is_not(None),
            Application.follow_up_due <= end_of_today,
            Application.status.not_in(tuple(CLOSED_STATUSES)),
        )
    ).all()
    for application, job in applications:
        due = application.follow_up_due
        if due is not None:
            items.append(
                FollowUp(
                    job.title,
                    job.company.name,
                    application.next_step,
                    due,
                    overdue(due),
                    kind="application",
                )
            )
    items.sort(key=lambda item: item.due)
    return items[:MAX_FOLLOW_UPS], items[MAX_FOLLOW_UPS:]


def _deadlines(session: Session, today: date, settled: set[int]) -> list[Deadline]:
    """Return deadlines in the next seven days (today included): ranked and tracked jobs.

    Not only the five shown cards: a job already reacted to, or ranked lower, still has a deadline
    worth seeing, unless the user applied or turned it down.
    """
    last = today + timedelta(days=7)  # as the Tracker and a card's "in 7 days" count (CH-384)
    found = []
    # Asked of the database, so that ten thousand postings aren't loaded to find a few dates.
    stated = func.substr(func.json_extract(Job.structured_fields, "$.fields.deadline"), 1, 10)
    this_week = stated.between(today.isoformat(), last.isoformat())
    ranked = session.scalars(
        only_visible_copies(
            select(Job)
            .join(Assessment, Assessment.job_id == Job.id)
            .where(
                Assessment.filter_passed.is_(True),
                Assessment.fit_score.is_not(None),
                Job.status != "closed",
                this_week,
            )
        )
    ).all()
    # Jobs the user tracks count too when they have no score yet or no longer pass the filters.
    tracked = session.scalars(
        select(Job)
        .join(Application, Application.job_id == Job.id)
        .where(Application.status.in_(TO_APPLY_STATUSES), this_week)
        .order_by(Job.id)
    )
    # As the Tracker does: open while any posting of the job is (CH-360).
    more = [job for job in tracked if open_posting(session, job) is not None]

    def due_text(job: Job) -> str:
        return str(((job.structured_fields or {}).get("fields") or {}).get("deadline"))[:10]

    # Looking up a job's other postings reads its whole company, so only where there may be one.
    keys = Counter(job.dedupe_key for job in {*ranked, *more})
    tracked_at = {job.company_id for job in more}
    listed: set[int] = set()
    for job in sorted((*ranked, *more), key=due_text):  # of two dates for one job, the earlier
        # The same job at another site is no second deadline; another opening is (CH-382).
        if job.id in settled or job.id in listed:
            continue
        twin = keys[job.dedupe_key] > 1 or job.company_id in tracked_at
        if twin and with_other_postings(session, {job.id}) & listed:
            continue
        listed.add(job.id)
        try:
            when = date.fromisoformat(due_text(job))
        except ValueError:
            continue
        if today <= when <= last:
            link = safe_link((open_posting(session, job) or job).url)
            found.append(Deadline(job.title, job.company.name, when, link))
    return sorted(found, key=lambda d: (d.when, d.title))
