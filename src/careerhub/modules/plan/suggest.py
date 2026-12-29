"""Builds this week's suggested plan from settings, calendar files, and the shortlist."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from careerhub.core.settings import Settings
from careerhub.modules.plan.apple import AppleCalendar, CalendarUnavailable, open_event_kit_store
from careerhub.modules.plan.freebusy import Interval, daily_windows, free_windows
from careerhub.modules.plan.ics import IcsCalendar
from careerhub.modules.plan.weekly import Unplaced, WeekPlan, build_tasks, plan_week
from careerhub.profile.models import WEEKDAYS, PlanSettings, WorkingHours

DAYS = 7


def working_windows(first_day: date, zone: ZoneInfo, hours: WorkingHours) -> list[Interval]:
    """Return the working window of each of the next `DAYS` days (a day off has none)."""
    windows: list[Interval] = []
    for offset in range(DAYS):
        day = first_day + timedelta(days=offset)
        window = hours.for_day(WEEKDAYS[day.weekday()])
        if window is not None:
            windows += daily_windows(day, 1, zone, *window)
    return windows


def suggest_week(
    session: Session,
    settings: Settings,
    budget_hours: float,
    now: datetime,
    plan: PlanSettings | None = None,
) -> WeekPlan:
    """Plan the next seven days. Only free time from now on is used; nothing is sent or saved."""
    plan = plan or PlanSettings()
    zone = ZoneInfo(settings.timezone)
    today = now.astimezone(zone).date()
    windows = [
        Interval(max(window.start, now), window.end)
        for window in working_windows(today, zone, plan.working_hours)
        if window.end > now
    ]
    if not windows:
        some = working_windows(today, zone, plan.working_hours)
        why = (
            "no working hours are left in the next seven days"
            if some
            else "every day is off in your working hours"
        )
        waiting = [Unplaced(task, why) for task in build_tasks(session, zone, plan, now)]
        return WeekPlan(round(budget_hours * 60), unplaced=waiting)
    horizon_start, horizon_end = windows[0].start, windows[-1].end
    busy: list[Interval] = []
    problems: list[str] = []
    for name in settings.calendar_files:
        calendar = IcsCalendar.from_file(Path(name).expanduser(), zone)
        busy += calendar.busy(horizon_start, horizon_end)
        if calendar.unread:
            problems.append(
                f"Some events in {Path(name).name} can't be read, so this plan may double-book you."
            )
    if settings.use_apple_calendar:
        try:
            apple = AppleCalendar(open_event_kit_store(), settings.apple_calendars)
            busy += apple.busy(horizon_start, horizon_end)
            if missing := apple.missing():  # its events are unknown, not absent (CH-288)
                names = ", ".join(repr(name) for name in missing)
                problems.append(
                    f"No Apple calendar is called {names}, so its events are not counted and this "
                    "plan may double-book you. Check apple_calendars in settings.json."
                )
        except CalendarUnavailable as error:
            problems.append(str(error))  # fall back to the other sources, and say so
    free = free_windows(busy, windows, plan.min_gap_minutes)
    tasks = build_tasks(session, zone, plan, now, free)
    result = plan_week(tasks, free, round(budget_hours * 60), zone, plan.daily_share)
    result.problems.extend(problems)
    return result
