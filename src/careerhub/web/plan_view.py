"""What the Plan tab shows (CH-143, CH-241): a suggested plan, or the one the user kept.

Reading changes nothing, and nothing is written to any calendar; `plan_actions` has the buttons.

The plan itself comes from `suggest_week` (ADR-0027); this module only arranges it for a page:
blocks grouped by day, how much of the time budget is used, which free/busy sources were used, and
any calendar problem in words. A calendar that cannot be read never breaks the page.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from careerhub.core.models import Job, utcnow
from careerhub.core.settings import Settings, load_settings
from careerhub.modules.plan import WeekPlan, suggest_week
from careerhub.modules.plan.ics import IcsError
from careerhub.modules.plan.kept import (
    KeptBlock,
    Progress,
    kept_blocks,
    minutes_done_this_week,
    progress,
)
from careerhub.modules.plan.weekly import stated_due
from careerhub.profile.files import load_preferences


@dataclass(frozen=True)
class BlockView:
    """One planned block as shown: when, what, and the deadline that made it urgent."""

    start: str
    end: str
    title: str
    minutes: int
    due: str | None
    #: For a kept plan: the saved block's id, and "open", "done", "tracker" (done there), "dropped".
    block_id: int | None = None
    state: str = "open"


@dataclass(frozen=True)
class DayView:
    """The blocks of one day."""

    heading: str
    blocks: list[BlockView]


@dataclass(frozen=True)
class PlanView:
    """Everything the Plan tab shows."""

    days: list[DayView] = field(default_factory=list)
    unplaced: list[str] = field(default_factory=list)
    planned_minutes: int = 0
    #: The whole weekly budget, and how much of it blocks marked done have used already.
    budget_minutes: int = 0
    done_minutes: int = 0
    sources: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    #: Set when the user kept a plan: how much of it is done.
    progress: Progress | None = None

    @property
    def done_text(self) -> str:
        """Describe progress, such as "2 of 5 blocks done, 3h of 6h 30m"."""
        p = self.progress
        if p is None:
            return ""
        blocks = "block" if p.total == 1 else "blocks"
        minutes = f"{_hours(p.done_minutes)} of {_hours(p.total_minutes)}"
        return f"{p.done} of {p.total} {blocks} done, {minutes}"

    @property
    def used(self) -> str:
        """Describe the budget use: "2h planned of your 5h a week, and 1h already done"."""
        done = f", and {_hours(self.done_minutes)} already done" if self.done_minutes else ""
        budget = _hours(self.budget_minutes)
        return f"{_hours(self.planned_minutes)} planned of your {budget} a week{done}"


def _hours(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{rest}m"
    return f"{hours}h {rest:02d}m" if rest else f"{hours}h"


def sources_used(settings: Settings) -> list[str]:
    """Say where free time came from: working hours, calendar files (names only), Apple Calendar."""
    parts = ["Working hours"]
    parts += [f"Calendar file {Path(name).name}" for name in settings.calendar_files]
    if settings.use_apple_calendar:
        parts.append("Apple Calendar (free and busy times only)")
    if len(parts) == 1:
        parts[0] = "Working hours only (no calendar is connected)"
    return parts


def suggest(session: Session, now: datetime) -> WeekPlan:
    """Suggest the next seven days, within what is left of this week's budget."""
    preferences = load_preferences()
    budget = preferences.weekly_time_budget_hours if preferences else 5.0
    left = budget - minutes_done_this_week(session, now) / 60
    settings = load_settings()
    return suggest_week(
        session, settings, max(left, 0.0), now, preferences.plan if preferences else None
    )


def _block_view(
    title: str, start: datetime, end: datetime, due: date | None, zone: ZoneInfo
) -> tuple[date, BlockView]:
    """Return a block's day and how it is shown, in the user's timezone."""
    minutes = int((end - start).total_seconds() // 60)
    start, end = start.astimezone(zone), end.astimezone(zone)
    due_day = due.strftime("%a %b %d") if due else None
    view = BlockView(start.strftime("%H:%M"), end.strftime("%H:%M"), title, minutes, due_day)
    return start.date(), view


def _by_day(blocks: list[tuple[date, BlockView]]) -> list[DayView]:
    """Group blocks under a heading per day."""
    days: dict[date, list[BlockView]] = {}
    for day, view in blocks:
        days.setdefault(day, []).append(view)
    return [DayView(day.strftime("%A, %b %d"), days[day]) for day in sorted(days)]


def _kept_view(session: Session, kept: list[KeptBlock], zone: ZoneInfo) -> PlanView:
    """Arrange the plan the user kept, with what is done."""
    views = []
    for item in kept:
        block = item.block
        job = session.get(Job, block.job_id) if block.job_id is not None else None
        due = stated_due(block, job, zone)
        day, view = _block_view(block.title, block.starts_at, block.ends_at, due, zone)
        state: str = item.state
        if item.from_tracker:
            state = "tracker" if block.kind == "apply" else "logged"
        views.append((day, replace(view, block_id=block.id, state=state)))
    return PlanView(days=_by_day(views), progress=progress(kept))


def gather_plan(session: Session, now: datetime | None = None) -> PlanView:
    """Return the kept plan if there is one, else a suggestion for the seven days from `now`."""
    now = now or utcnow()
    settings = load_settings()
    zone = ZoneInfo(settings.timezone)
    kept = kept_blocks(session, now)
    if kept:
        return _kept_view(session, kept, zone)
    preferences = load_preferences()
    budget = preferences.weekly_time_budget_hours if preferences else 5.0
    sources = sources_used(settings)
    try:
        plan = suggest(session, now)
    except IcsError as error:
        return PlanView(
            budget_minutes=round(budget * 60),
            sources=sources,
            problems=[f"A calendar file could not be read, so no plan was made: {error}"],
        )
    blocks = [
        _block_view(
            b.task.title,
            b.start,
            b.end,
            b.task.due.astimezone(zone).date() if b.task.due else None,
            zone,
        )
        for b in plan.blocks
    ]
    return PlanView(
        days=_by_day(blocks),
        unplaced=[f"{item.task.title} ({item.reason})" for item in plan.unplaced],
        planned_minutes=plan.planned_minutes,
        budget_minutes=round(budget * 60),
        done_minutes=minutes_done_this_week(session, now),
        sources=sources,
        problems=list(plan.problems),
    )
