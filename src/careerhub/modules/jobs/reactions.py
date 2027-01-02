"""The user's reactions to jobs: interested, not interested (with a reason), applied (CH-140).

A reaction is saved in the `feedback` table; the newest one for a job is the one that counts. It
can be undone for a few seconds. Reactions hide a job from Today and are counted for the shortlist
precision metric; they never change a stored score. They also steer the daily exploration pick
(`explore.py`).
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from careerhub.core.models import REACTIONS, REASONS, Application, Feedback, Job, utcnow
from careerhub.modules.jobs.applications import (
    TO_APPLY_STATUSES,
    restore,
    snapshot,
    sync_with_reaction,
)
from careerhub.modules.jobs.same_job import with_other_postings

#: How long after reacting the user may undo it.
UNDO_SECONDS = 10


class ReactionError(ValueError):
    """The reaction can't be saved; the message says why in plain words."""


def react(
    session: Session,
    job_id: int,
    reaction: str,
    reason: str | None = None,
) -> Feedback:
    """Save a reaction to a job. A reason is allowed only with "not_interested"."""
    if reaction not in REACTIONS:
        raise ReactionError(f"Unknown reaction {reaction!r}.")
    if reason is not None and reason != "":
        if reaction != "not_interested":
            raise ReactionError("Only 'not interested' takes a reason.")
        if reason not in REASONS:
            raise ReactionError(f"Unknown reason {reason!r}.")
    if session.get(Job, job_id) is None:
        raise ReactionError("That job no longer exists.")
    row = Feedback(job_id=job_id, reaction=reaction, reason=reason or None)
    session.add(row)
    session.flush()
    before = snapshot(session, job_id)
    # one commit for the reaction and the tracker change, so they never disagree (CH-142)
    sync_with_reaction(session, job_id, reaction, commit=False)
    row.tracker_change = {"before": before, "after": snapshot(session, job_id)}
    session.commit()
    return row


def undo(
    session: Session, job_id: int, feedback_id: int | None = None, now: datetime | None = None
) -> bool:
    """Take back one reaction to a job if it was made within `UNDO_SECONDS`.

    The card's Undo button carries the id of the reaction it made, so it can only take back that
    one (not a newer reaction from another tab). Without an id, the newest reaction is meant.
    """
    now = now or utcnow()
    query = select(Feedback).where(Feedback.job_id == job_id)
    if feedback_id is not None:
        query = query.where(Feedback.id == feedback_id)
    target = session.scalars(query.order_by(Feedback.id.desc()).limit(1)).first()
    if target is None or now - target.created_at > timedelta(seconds=UNDO_SECONDS):
        return False
    change = target.tracker_change
    newer = session.scalars(
        select(Feedback)
        .where(Feedback.job_id == job_id, Feedback.id > target.id)
        .order_by(Feedback.id)
        .limit(1)
    ).first()
    session.execute(delete(Feedback).where(Feedback.id == target.id))
    session.flush()
    if newer is not None:
        # A newer reaction stands. If it is undone too, it goes back to before this one.
        if change is not None and newer.tracker_change is not None:
            newer.tracker_change = {**newer.tracker_change, "before": change["before"]}
    elif change is not None:
        restore(session, job_id, change["before"], change["after"])
    session.flush()  # before expiring, which would drop changes not written yet
    session.expire_all()
    session.commit()
    return True


def reacted_job_ids(session: Session) -> set[int]:
    """Return the ids of jobs the user has reacted to (Today hides them)."""
    return set(session.scalars(select(Feedback.job_id).distinct()))


def handled_job_ids(session: Session, settled: set[int] | None = None) -> set[int]:
    """Return jobs the user has reacted to or tracks: they are not news, so Today leaves them out.

    A job can be tracked without a reaction, from the Tracker (CH-235). Other postings of the job
    count too (CH-260), except a repost of one the user is still interested in: that is good news.
    A page that has `settled_job_ids` already can pass them, so they aren't worked out twice.
    """
    handled = reacted_job_ids(session) | set(session.scalars(select(Application.job_id)))
    settled = settled_job_ids(session) if settled is None else settled
    return with_other_postings(session, handled - settled) | settled


def applied_job_ids(session: Session) -> set[int]:
    """Return jobs applied for (or further along), by the Tracker or, without one, a reaction.

    Other sources' postings of the job count too.
    """
    return with_other_postings(session, _applied(session))


def _applied(session: Session) -> set[int]:
    """Return the postings the user applied for, each only under its own id."""
    tracked = {
        row.job_id: row.status not in TO_APPLY_STATUSES
        # Withdrawn before ever applying is not an application.
        and not (row.status == "withdrawn" and row.applied_at is None)
        for row in session.scalars(select(Application))
    }
    newest = select(func.max(Feedback.id)).group_by(Feedback.job_id)
    reacted = session.scalars(
        select(Feedback.job_id).where(Feedback.id.in_(newest), Feedback.reaction == "applied")
    )
    applied = {job_id for job_id, is_applied in tracked.items() if is_applied}
    return applied | {job_id for job_id in reacted if job_id not in tracked}


def settled_job_ids(session: Session) -> set[int]:
    """Return jobs with nothing left to plan: applied for (or further), or not interested.

    The Tracker's status wins over an "applied" reaction, because the user may have changed it there
    since (CH-235). A job that is only "interested" or "reached out" is not settled: the user may
    still want to apply. Other postings of a settled job are settled too, reposts included (CH-260),
    unless the user put the repost itself in the Tracker as one to apply to (CH-360). Then a later
    repost of that one is open too, until the user settles one of those (CH-361).
    """
    newest = select(func.max(Feedback.id)).group_by(Feedback.job_id)
    # Turned down, and then set to a status that still needs applying: wanted again (CH-317).
    status = {row.job_id: row.status for row in session.scalars(select(Application))}
    declined = {
        row.job_id
        for row in session.scalars(
            select(Feedback).where(Feedback.id.in_(newest), Feedback.reaction == "not_interested")
        )
        if not (
            status.get(row.job_id) in TO_APPLY_STATUSES
            and (row.tracker_change or {}).get("revived")
        )
    }
    over = select(Application.job_id).where(Application.status.not_in(TO_APPLY_STATUSES))
    settled = _applied(session) | set(session.scalars(over)) | declined
    everything = with_other_postings(session, settled, reposts=True)
    wanted = {i for i, tracked in status.items() if tracked in TO_APPLY_STATUSES} & everything
    if not wanted:
        return everything
    itself = with_other_postings(session, settled)
    wanted -= itself
    revived = with_other_postings(session, wanted, reposts=True)
    for job_id in settled & revived:
        after = with_other_postings(session, {job_id}, reposts=True)
        if not after & wanted:  # settled after the wanted one, so what follows it is settled too
            revived -= after
    return everything - (revived - itself)


def current_reaction(session: Session, job_id: int) -> str | None:
    """Return the newest reaction to a job, or None."""
    return session.scalars(
        select(Feedback.reaction)
        .where(Feedback.job_id == job_id)
        .order_by(Feedback.id.desc())
        .limit(1)
    ).first()


def reaction_counts(session: Session, job_ids: Collection[int] | None = None) -> dict[str, int]:
    """Count jobs by their current reaction (the newest one per job), for the precision metric.

    The PRD's goal is that at least half of each day's top 5 are marked "interested"; "applied"
    counts as interested too.
    """
    newest = select(func.max(Feedback.id)).group_by(Feedback.job_id)
    query = select(Feedback.reaction, func.count()).where(Feedback.id.in_(newest))
    if job_ids is not None:
        query = query.where(Feedback.job_id.in_(job_ids))
    counts = {reaction: 0 for reaction in REACTIONS}
    for reaction, number in session.execute(query.group_by(Feedback.reaction)):
        counts[reaction] = number
    return counts
