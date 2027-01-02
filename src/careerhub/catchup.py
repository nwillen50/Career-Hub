"""Catch up a night that was skipped because the Mac was on battery (CH-181).

`hub nightly --if-plugged-in` skips on battery. That skip is recorded in the run log as step
`nightly_skip` (it is not a failed run). A second launchd job (`com.careerhub.catchup`) runs
`hub nightly --catch-up` every 30 minutes; `decide` says whether this is the moment to run the
full nightly once: tonight's run was skipped for battery, no nightly run has finished since (one
that was cut off is tried once more), none is running now, the Mac is plugged in, and it is before
the cutoff (`catchup_until`, local time). Anything unclear means do nothing: an unreadable power
source is handled by the main job, which runs anyway. The run lock (`core/runlock.py`) makes sure
two runs never overlap.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.models import RunLog, utcnow
from careerhub.core.runlock import run_is_alive
from careerhub.core.settings import Settings, load_settings
from careerhub.schedule import parse_clock

SKIP_STEP = "nightly_skip"
NIGHTLY_STEP = "nightly"
#: A catch-up that was cut off is tried again, but not for ever.
MAX_CUT_OFF = 2
#: A skip older than this is no longer told: the schedule was probably stopped.
REMEMBER_SKIP = timedelta(days=3)


@dataclass(frozen=True)
class CatchUpDecision:
    """Whether to run the nightly now, and the reason in plain words."""

    run: bool
    reason: str


def record_skip(session: Session, now: datetime | None = None) -> RunLog:
    """Record that tonight's run was skipped because the Mac is on battery."""
    moment = now or utcnow()
    row = RunLog(
        step=SKIP_STEP,
        status="succeeded",
        started_at=moment,
        finished_at=moment,
        error_summary="skipped: on battery",
    )
    session.add(row)
    session.commit()
    return row


def _latest(session: Session, step: str) -> RunLog | None:
    return session.scalars(
        select(RunLog)
        .where(RunLog.step == step)
        .order_by(RunLog.started_at.desc(), RunLog.id.desc())
    ).first()


def _closes(skip: RunLog, settings: Settings) -> datetime:
    """Return when it is too late to catch `skip` up: the first cutoff after the run was due.

    A skip at 23:00 can still be caught up at 00:30. One recorded late, because the Mac was opened
    on battery at 9:00 and macOS then started the 2:00 job, is past its cutoff already (CH-275).
    Both times are on the Mac's own clock, which is what macOS starts jobs by; on a trip it can
    differ from the `timezone` setting.
    """
    hour, minute = parse_clock(settings.nightly_run_time)
    # Plain clock times, and the offset only at the end: it can change in between (CH-363).
    skipped = skip.started_at.astimezone().replace(tzinfo=None)
    due = skipped.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if due > skipped:
        due -= timedelta(days=1)
    hour, minute = parse_clock(settings.catchup_until)
    closes = due.replace(hour=hour, minute=minute)
    return (closes if closes > due else closes + timedelta(days=1)).astimezone()


def decide(session: Session, now: datetime, power: str, settings: Settings) -> CatchUpDecision:
    """Say whether to run the nightly now to catch up a battery skip."""
    skip = _latest(session, SKIP_STEP)
    if skip is None:
        return CatchUpDecision(False, "tonight's run was not skipped for battery")
    closes = _closes(skip, settings)
    if now >= closes:
        past = f"it is past the cutoff ({settings.catchup_until})"
        return CatchUpDecision(False, past if now.astimezone().date() == closes.date() else
                               "tonight's run was not skipped for battery")  # fmt: skip
    # A run that is alive blocks a catch-up whenever it started, even before the skip was recorded.
    # One that was cut off keeps the status "running", so only the run lock can tell.
    if run_is_alive():
        return CatchUpDecision(False, "a run is in progress")
    since = session.scalars(
        select(RunLog.status).where(
            RunLog.step == NIGHTLY_STEP, RunLog.started_at >= skip.started_at
        )
    ).all()
    # None is alive here, so one that still says "running" was cut off (CH-315).
    if any(status != "running" for status in since):
        return CatchUpDecision(False, "a run has already happened since the skip")
    if len(since) >= MAX_CUT_OFF:
        return CatchUpDecision(False, "the catch-up was cut off twice")
    if power != "ac":
        return CatchUpDecision(False, "the Mac is not plugged in" if power == "battery" else
                               "the power source could not be read")  # fmt: skip
    return CatchUpDecision(True, "plugged in after a skipped night")


def missed_night(session: Session, now: datetime, settings: Settings) -> str | None:
    """Say that the last night was skipped on battery and nothing has run since, or None (CH-323).

    The icon, Today and the morning notification use this: a week of such mornings looked fine.
    """
    skip = _latest(session, SKIP_STEP)
    if skip is None or now - skip.started_at > REMEMBER_SKIP:
        return None
    ran = select(RunLog.id).where(RunLog.step == NIGHTLY_STEP, RunLog.started_at >= skip.started_at)
    if session.scalar(ran.limit(1)) is not None or run_is_alive():
        return None
    line = "Last night's run was skipped because the Mac was on battery."
    if now < _closes(skip, settings):
        return f"{line} It still runs if you plug the Mac in before {settings.catchup_until}."
    return f"{line} Run hub nightly now, or leave the Mac plugged in tonight."


def catchup_note(
    session: Session, zone: ZoneInfo, settings: Settings | None = None, now: datetime | None = None
) -> str | None:
    """Return the System status line for the latest skip, or None if there was none lately.

    Only a run before the cutoff is a catch-up; the next night's run is not. The line goes away a
    day after the cutoff.
    """
    skip = _latest(session, SKIP_STEP)
    if skip is None:
        return None
    closes = _closes(skip, settings or load_settings())
    now = now or utcnow()
    if now > closes + timedelta(days=1):
        return None
    ran = session.scalars(
        select(RunLog)
        .where(
            RunLog.step == NIGHTLY_STEP,
            RunLog.started_at >= skip.started_at,
            RunLog.started_at < closes.astimezone(UTC),
        )
        .order_by(RunLog.started_at.desc())
    ).first()
    when = skip.started_at.astimezone(zone)
    line = f"Skipped on battery at {when:%a %b %d}, {when:%H:%M}"
    if ran is None:
        return f"{line}; " + ("no catch-up has run yet." if now < closes else "not caught up.")
    started = f"{ran.started_at.astimezone(zone):%H:%M}"
    if ran.status == "failed":
        return f"{line}; the catch-up at {started} failed."
    if ran.status == "running":
        return f"{line}; a catch-up started at {started}."
    return f"{line}, caught up at {started}."
