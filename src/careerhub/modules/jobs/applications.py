"""Applications the user is tracking, saved views of them, and a CSV export (CH-142).

Career Hub never applies for anything: the user applies, then marks the job Applied (here or by the
Applied reaction) and the application is recorded. Nothing here sends or submits.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo

from sqlalchemy import or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from careerhub.core.companies import names_of
from careerhub.core.localtime import user_day
from careerhub.core.models import (
    APPLICATION_STATUSES,
    Application,
    Company,
    Feedback,
    Interaction,
    Job,
    Person,
    utcnow,
)
from careerhub.core.people import employer_before
from careerhub.core.search import fold
from careerhub.modules.jobs.store import only_visible_copies
from careerhub.modules.network import warm_paths

#: Saved views, as (key, label). "all" shows every application.
VIEWS = (
    ("all", "All"),
    ("followups_due", "Follow-ups due"),
    ("applied_no_reply", "Applied, no reply in 10+ days"),
    ("interviewing", "Interviewing"),
    ("deadlines_week", "Deadlines in the next 7 days"),
    ("interested_stale", "Interested but not applied for over a week"),
    ("warm_path", "Has a warm path"),
    ("interested", "Interested"),
)
NO_REPLY_DAYS = 10
STALE_INTEREST_DAYS = 7
STATUS_LABELS = {
    "interested": "Interested",
    "reached_out": "Reached out or referred",
    "applied": "Applied",
    "interviewing": "Interviewing",
    "offer": "Offer",
    "rejected": "Rejected",
    "withdrawn": "Withdrawn",
    "ghosted": "Ghosted",
}


#: How far along a status is; a reaction may move an application forward, never back.
_RANK = {
    "interested": 0, "reached_out": 1, "applied": 2, "interviewing": 3, "offer": 4,
    "rejected": 5, "withdrawn": 5, "ghosted": 5,
}  # fmt: skip
#: Statuses where nothing more is due (no follow-up or deadline to chase).
CLOSED_STATUSES = frozenset({"rejected", "withdrawn", "ghosted"})
#: Statuses where the user has not applied yet, so applying is still worth planning.
TO_APPLY_STATUSES = frozenset({"interested", "reached_out"})
#: "Applied" taken back within this time was a mistake, not an application.
CORRECTION_TIME = timedelta(hours=1)
#: "Interested" for longer than this after "Applied" was meant, not a slip in the menu.
SLIP_TIME = timedelta(days=1)


class TrackerError(ValueError):
    """The change can't be made; the message says why in plain words."""


@dataclass(frozen=True)
class TrackerRow:
    """One application as the Tracker lists it."""

    application_id: int
    job_id: int
    company: str
    title: str
    status: str
    applied_at: datetime | None
    follow_up_due: datetime | None
    next_step: str | None
    deadline: str | None
    location: str | None = None
    #: True when the posting is gone and the user hasn't applied: there is nothing to apply to.
    posting_closed: bool = False


def track(
    session: Session,
    job_id: int,
    status: str,
    now: datetime | None = None,
    forward_only: bool = False,
    commit: bool = True,
) -> Application:
    """Start tracking a job, or change its status. "Applied" stamps the date the first time.

    "Applied" can be a mistake, and so can going back from it (CH-289). Back to Interested within
    `CORRECTION_TIME` removes the date. An older date stays, and holds if Applied is chosen again
    soon; after more than `SLIP_TIME` as Interested, you applied now and not then.

    With `forward_only` (a reaction on a card) the status never moves back: clicking Interested on
    a job you are interviewing for leaves it Interviewing.
    """
    if status not in APPLICATION_STATUSES:
        raise TrackerError(f"Unknown status {status!r}.")
    if session.get(Job, job_id) is None:
        raise TrackerError("That job no longer exists.")
    now = now or utcnow()
    application = session.scalars(select(Application).where(Application.job_id == job_id)).first()
    if application is None:
        application = Application(job_id=job_id, status=status)
        session.add(application)
        was = None
    else:
        was = application.status
    if not forward_only and was != status:
        _note_revival(session, job_id, status)
    if not (forward_only and _RANK[application.status] >= _RANK[status]):
        application.status = status
    stamped = application.applied_at
    if was == "interested" and application.status in ("applied", "reached_out"):
        _forget_old_date(application, now)
    elif stamped and application.status == "interested" and now - stamped < CORRECTION_TIME:
        application.applied_at = None
    if application.status == "applied" and application.applied_at is None:
        application.applied_at = now
    if commit:
        session.commit()
    return application


def _forget_old_date(application: Application, now: datetime) -> None:
    """Drop the date of a mistaken "Applied" once the job has been Interested beyond a slip."""
    if application.applied_at and now - application.updated_at > SLIP_TIME:
        application.applied_at = None


def _keep_the_clock(application: Application) -> None:
    """Let a note leave alone how long the job has been Interested (`updated_at`), see `track`.

    The old date is judged only when the user says "Applied" again. A note must not remove it: going
    back to Interested may have been the slip (CH-333).
    """
    if application.status == "interested":
        flag_modified(application, "updated_at")  # saved as it is, instead of set to now


def _note_revival(session: Session, job_id: int, status: str) -> None:
    """Remember that a job turned down on its card was set to `status` in the Tracker since.

    Its status alone can't say so: it may go back to what it was when it was turned down (CH-318).
    """
    newest = session.scalars(
        select(Feedback).where(Feedback.job_id == job_id).order_by(Feedback.id.desc()).limit(1)
    ).first()
    if newest is not None and newest.reaction == "not_interested" and newest.tracker_change:
        change = {**newest.tracker_change, "revived": status in TO_APPLY_STATUSES}
        newest.tracker_change = change


def _in_touch(
    session: Session, company: Company, since: datetime, until: datetime | None = None
) -> bool:
    """Say whether a contact with someone at `company` is logged from `since` on (to `until`).

    Someone who has changed company counts at the old one too: that is where they were when you
    wrote about your application (CH-352).
    """
    names = names_of(company)
    logged = (
        select(Person)
        .join(Interaction, Interaction.person_id == Person.id)
        .where(Interaction.occurred_at >= since)
    )
    if until is not None:
        logged = logged.where(Interaction.occurred_at <= until)
    return any(
        person.company_id == company.id or names & employer_before(person)
        for person in session.scalars(logged.distinct())
    )


def mark_ghosted(session: Session, days: int, now: datetime | None = None) -> int:
    """Mark long-silent applications as Ghosted and return how many (CH-168).

    An application still "applied" is silent when nothing has happened for `days` days: it was
    applied for, edited or changed (`updated_at`), and nobody at the company was contacted
    (an Interaction with someone who works there) in that time. An application with a follow-up
    date still ahead is not silent. Changing the status back makes it
    active again, and it counts as a change, so it is not re-marked until another `days` pass.
    """
    now = now or utcnow()
    cutoff = now - timedelta(days=days)
    marked = 0
    for application, company in session.execute(
        select(Application, Company)
        .join(Job, Job.id == Application.job_id)
        .join(Company, Company.id == Job.company_id)
        .where(Application.status == "applied", Application.updated_at < cutoff)
    ).all():
        if application.applied_at is not None and application.applied_at >= cutoff:
            continue
        due = application.follow_up_due
        if due is not None and user_day(due) >= user_day(now):
            continue  # the user scheduled a follow-up, perhaps for today: not silent
        # A contact dated in the future has not happened yet, so it protects nothing.
        if _in_touch(session, company, cutoff, now):
            continue
        application.status = "ghosted"
        marked += 1
    if marked:
        session.commit()
    return marked


def sync_with_reaction(
    session: Session, job_id: int, newest: str | None, commit: bool = True
) -> None:
    """Keep the tracker in line with the newest reaction to a job.

    Interested or Applied start tracking (never moving a status back). "Not interested" removes an
    application that is still interested or applied and has nothing of yours added to it.
    `snapshot` and `restore` take a reaction back.
    """
    if newest in ("interested", "applied"):
        track(session, job_id, newest, forward_only=True, commit=False)
    else:
        application = _find(session, job_id)
        if (
            application is not None
            and _untouched(application)
            and application.status in ("interested", "applied")
        ):
            session.delete(application)
    if commit:
        session.commit()


def _find(session: Session, job_id: int) -> Application | None:
    """Return the application for a job, if it is tracked."""
    return session.scalars(select(Application).where(Application.job_id == job_id)).first()


def tracker_status(session: Session, job_id: int) -> str | None:
    """Return the status a job has in the Tracker, or None when it isn't there."""
    application = _find(session, job_id)
    return application.status if application is not None else None


#: How long ago an application was added or changed decides "over a week" and Ghosted, so an undo
#: puts these back too.
_KEPT_TIMES = ("created_at", "updated_at")


def snapshot(session: Session, job_id: int) -> dict[str, str | None] | None:
    """Return what a reaction can change about a job in the tracker (None if it is not tracked)."""
    session.flush()
    application = _find(session, job_id)
    if application is None:
        return None
    times = {name: getattr(application, name) for name in ("applied_at", *_KEPT_TIMES)}
    return {
        "status": application.status,
        **{name: moment.isoformat() if moment else None for name, moment in times.items()},
    }


def restore(
    session: Session,
    job_id: int,
    before: dict[str, str | None] | None,
    after: dict[str, str | None] | None,
) -> None:
    """Put a job's tracker entry back to `before`, unless it changed again since `after`.

    An entry the reaction created goes away again, but not once the user added something to it.
    """
    if _state(snapshot(session, job_id)) != _state(after) or _state(before) == _state(after):
        return
    application = _find(session, job_id)
    if before is None:
        if application is not None and _untouched(application):
            session.delete(application)
        return
    if application is None:
        application = Application(job_id=job_id)
        session.add(application)
    application.status = str(before["status"])
    for name in ("applied_at", *_KEPT_TIMES):
        moment = before[name]
        setattr(application, name, datetime.fromisoformat(moment) if moment else None)


def _state(entry: dict[str, str | None] | None) -> tuple[str | None, str | None] | None:
    """Return the part of a snapshot that says whether the entry changed."""
    return None if entry is None else (entry["status"], entry["applied_at"])


def _untouched(application: Application) -> bool:
    """Say whether the entry holds nothing the user added by hand."""
    return not any(
        (
            application.next_step,
            application.follow_up_due,
            application.referrer,
            application.resume_variant,
        )
    )


def set_follow_up(session: Session, application_id: int, due: datetime | None) -> Application:
    """Set (or clear, with None) the follow-up date of an application."""
    application = session.get(Application, application_id)
    if application is None:
        raise TrackerError("That application no longer exists.")
    _keep_the_clock(application)
    application.follow_up_due = due
    session.commit()
    return application


def set_next_step(session: Session, application_id: int, text: str) -> Application:
    """Set the next step (a few words the user wrote); an empty text clears it."""
    application = session.get(Application, application_id)
    if application is None:
        raise TrackerError("That application no longer exists.")
    _keep_the_clock(application)
    application.next_step = " ".join(text.split())[:500] or None
    session.commit()
    return application


def _deadline(job: Job) -> str | None:
    value = ((job.structured_fields or {}).get("fields") or {}).get("deadline")
    return value if isinstance(value, str) else None


def _no_reply(session: Session, application: Application, job: Job) -> bool:
    """Say whether nobody at the company has been logged as in touch since the user applied."""
    if application.applied_at is None:
        return False
    return not _in_touch(session, job.company, application.applied_at)


def tracker_rows(
    session: Session,
    view: str = "all",
    text: str = "",
    statuses: Collection[str] = (),
    now: datetime | None = None,
) -> list[TrackerRow]:
    """List applications in a saved `view`, narrowed by `text` (company or title) and `statuses`."""
    if view not in dict(VIEWS):
        raise TrackerError(f"Unknown view {view!r}.")
    now = now or utcnow()
    wanted = fold(text).split()
    rows: list[TrackerRow] = []
    query = select(Application, Job).join(Job, Job.id == Application.job_id)
    for application, job in session.execute(query.order_by(Application.id)):
        if statuses and application.status not in statuses:
            continue
        if any(word not in fold(f"{job.company.name} {job.title}") for word in wanted):
            continue
        if not _in_view(session, view, application, job, now):
            continue
        rows.append(
            TrackerRow(
                application.id,
                job.id,
                job.company.name,
                job.title,
                application.status,
                application.applied_at,
                application.follow_up_due,
                application.next_step,
                _deadline(job),
                job.location,
                application.status in TO_APPLY_STATUSES and open_posting(session, job) is None,
            )
        )
    return rows


def open_posting(session: Session, job: Job) -> Job | None:
    """Return the posting that still stands for a tracked job: itself, or an open copy of it.

    None when it is over: its posting closed, and so did every copy. A job added by link closes with
    its company's board. When the board lists it again, only the board's own posting opens (CH-350).
    """
    if job.status != "closed":
        return job
    root = job.duplicate_of_id or job.id
    copies = select(Job).where(
        or_(Job.id == root, Job.duplicate_of_id == root), Job.status != "closed"
    )
    # Not a search site's old copy, which Today hides too.
    return session.scalars(only_visible_copies(copies).order_by(Job.id).limit(1)).first()


def _in_view(session: Session, view: str, a: Application, job: Job, now: datetime) -> bool:
    if view == "all":
        return True
    if view == "followups_due":
        return (
            a.follow_up_due is not None
            and user_day(a.follow_up_due) <= user_day(now)
            and a.status not in CLOSED_STATUSES
        )
    if view == "applied_no_reply":
        return (
            a.status == "applied"
            and a.applied_at is not None
            and a.applied_at <= now - timedelta(days=NO_REPLY_DAYS)
            and _no_reply(session, a, job)
        )
    if view == "interviewing":
        return a.status == "interviewing"
    if view == "deadlines_week":
        if a.status in CLOSED_STATUSES or open_posting(session, job) is None:
            return False
        try:
            due = date.fromisoformat((_deadline(job) or "")[:10])  # "...T17:00" is that day
        except ValueError:
            return False
        today = user_day(now)
        return today <= due <= today + timedelta(days=7)
    if view == "interested_stale":
        long_ago = now - timedelta(days=STALE_INTEREST_DAYS)
        waiting = a.status == "interested" and a.created_at <= long_ago
        return waiting and open_posting(session, job) is not None
    if view == "warm_path":
        return bool(warm_paths(session, job.company_id, limit=1, now=now))
    return a.status == "interested"  # "interested"


_RISKY = ("=", "+", "-", "@", "\t", "\r")


def _safe_cell(value: object) -> str:
    """Make a cell safe to open in a spreadsheet: text starting like a formula gets a quote."""
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(_RISKY) else text


def export_csv(rows: list[TrackerRow], zone: tzinfo | None = None) -> str:
    """Return `rows` as CSV text (company, role, status, applied, follow-up, next step).

    Dates are written in `zone` (the user's timezone) so the file agrees with the page.
    """

    def day(moment: datetime | None) -> str:
        if moment is None:
            return ""
        return (moment.astimezone(zone) if zone else moment).date().isoformat()

    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["Company", "Role", "Status", "Applied", "Follow-up", "Next step"])
    for row in rows:
        writer.writerow(
            [
                _safe_cell(row.company),
                _safe_cell(row.title),
                STATUS_LABELS.get(row.status, row.status),
                day(row.applied_at),
                day(row.follow_up_due),
                _safe_cell(row.next_step),
            ]
        )
    return out.getvalue()
