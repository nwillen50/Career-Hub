"""Records each run of a pipeline step in the `run_log` table.

Use `start_run` when a step begins and `finish_run` when it ends. If a run is interrupted, its row
stays `running`, which is how `ended_runs` and the next run can tell it never finished.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.models import LLMUsage, RunLog, utcnow
from careerhub.core.runlock import run_is_alive


def start_run(session: Session, step: str) -> RunLog:
    """Record that `step` has started and return its row (saved immediately)."""
    run = RunLog(step=step, status="running", started_at=utcnow())
    session.add(run)
    session.commit()
    return run


def close_interrupted_runs(session: Session, step: str) -> int:
    """Mark runs of `step` that never finished (still `running`) as failed "interrupted".

    A run that was cut off (power loss, a closed lid, a killed process) leaves its row `running`
    forever. Call this before starting the next run so the history says what really happened.
    Returns how many rows were closed.
    """
    stuck = list(
        session.scalars(select(RunLog).where(RunLog.step == step, RunLog.status == "running"))
    )
    for run in stuck:
        run.status = "failed"
        run.finished_at = utcnow()
        run.error_summary = "interrupted"
    if stuck:
        session.commit()
    return len(stuck)


#: A run marked `running` that needs no lock, started this long ago and has called no model since,
#: was cut off.
QUIET = timedelta(hours=1)
#: The steps that hold the run lock while they work (`core/runlock.py`).
LOCKED_STEPS = ("nightly", "refresh")
CUT_OFF = (
    "The run was cut off before it finished (the Mac was off or asleep, the disk was full, or it "
    "was stopped)."
)


def ended_runs(
    session: Session, steps: Sequence[str], now: datetime, limit: int = 20
) -> list[RunLog]:
    """Return the newest runs of `steps` that are over, also ones that were cut off.

    A run that was cut off keeps the status `running` until the next one starts, so the morning
    after it looked as if nothing was wrong (CH-262). One that is still working is left out, also
    when it started hours ago and the Mac slept in between (CH-274).
    """
    query = select(RunLog).where(RunLog.step.in_(steps))
    runs = session.scalars(query.order_by(RunLog.started_at.desc(), RunLog.id.desc()).limit(limit))
    return [run for run in runs if run.status != "running" or _is_dead(session, run, now)]


def why_it_failed(run: RunLog) -> str | None:
    """Return the reason an ended run failed, or None if it succeeded."""
    if run.status == "succeeded":
        return None
    if run.status == "running":
        return CUT_OFF
    if run.error_summary == "FetchError":
        return "No job board could be read. The Mac may have been offline."
    if run.error_summary == "ModelsRefused":
        return "Your models refused every job: a key, an account or a model's name needs attention."
    if run.error_summary == "DiskFullError":
        return "The disk is full. Free some space; the next run goes on from there."
    if run.error_summary == "DamagedError":
        return "A part of the database can't be read. Restore the newest backup (hub backup list)."
    return run.error_summary or "The last run failed."


def _is_dead(session: Session, run: RunLog, now: datetime) -> bool:
    """Say whether a `running` run is over.

    One that needs the run lock is alive only while it holds it, however long ago it started: a
    killed run was taken for a working one for an hour, and the morning's notification was about
    the night before (CH-323). Only one can hold it, so that is the newest one still running. Any
    other is over when it has shown no sign of life for `QUIET`.
    """
    if run.step in LOCKED_STEPS:
        newest = select(RunLog.id).where(RunLog.step.in_(LOCKED_STEPS), RunLog.status == "running")
        last = session.scalar(newest.order_by(RunLog.id.desc()).limit(1))
        return last != run.id or not run_is_alive()
    if now - run.started_at < QUIET:
        return False
    recent = select(LLMUsage.id).where(LLMUsage.run_id == run.id, LLMUsage.created_at > now - QUIET)
    return session.scalar(recent.limit(1)) is None


#: The most lines kept for one run, and the most characters of each.
MAX_LINES, MAX_LINE = 50, 500


def save_messages(
    session: Session, run: RunLog, problems: Sequence[str], notes: Sequence[str]
) -> None:
    """Keep a run's problems and notes for System status (they hold no personal data)."""
    run.problems = [line[:MAX_LINE] for line in problems[:MAX_LINES]]
    run.notes = [line[:MAX_LINE] for line in notes[:MAX_LINES]]
    session.commit()


def finish_run(
    session: Session,
    run: RunLog,
    items_processed: int = 0,
    error: BaseException | None = None,
) -> RunLog:
    """Mark `run` finished: `succeeded`, or `failed` if `error` is given.

    Only the error's *type name* is stored, never its message, because messages can quote
    personal data. Full detail belongs in the (redacted) log.
    """
    run.finished_at = utcnow()
    run.items_processed = items_processed
    run.status = "failed" if error is not None else "succeeded"
    run.error_summary = type(error).__name__ if error is not None else None
    session.commit()
    return run


def recent_runs(session: Session, limit: int = 10) -> list[RunLog]:
    """Return the most recent runs, newest first."""
    query = select(RunLog).order_by(RunLog.started_at.desc(), RunLog.id.desc()).limit(limit)
    return list(session.scalars(query))
