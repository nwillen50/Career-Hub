"""What the Tracker page shows (CH-157): applications as a sortable, filterable table.

Query parameters are checked here, never trusted: an unknown view, sort column, or status falls
back to the default. Dates are shown and entered in the user's timezone.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from careerhub.core.models import APPLICATION_STATUSES
from careerhub.core.settings import load_settings
from careerhub.modules.jobs.applications import (
    CLOSED_STATUSES,
    STATUS_LABELS,
    VIEWS,
    TrackerRow,
    export_csv,
    tracker_rows,
)

SORTS = ("company", "title", "status", "applied", "follow_up")


@dataclass(frozen=True)
class RowView:
    """One table row, ready for the template (dates as the user types them: YYYY-MM-DD)."""

    application_id: int
    job_id: int
    company: str
    title: str
    status: str
    applied: str
    follow_up: str
    next_step: str
    overdue: bool
    location: str = ""
    posting_closed: bool = False


@dataclass(frozen=True)
class TrackerQuery:
    """The checked filters and sort of one request."""

    view: str = "all"
    text: str = ""
    statuses: tuple[str, ...] = ()
    sort: str = "company"
    descending: bool = False
    #: True to list the applications under country and city headings (CH-170).
    group: bool = False

    def params(self, **change: str) -> str:
        """Return this query as a URL query string, with `change` applied."""
        from urllib.parse import urlencode

        values: dict[str, str] = {
            "view": self.view,
            "q": self.text,
            "sort": self.sort,
            "dir": "desc" if self.descending else "asc",
        }
        values["group"] = "place" if self.group else ""
        values.update(change)
        pairs = [(k, v) for k, v in values.items() if v and not (k == "view" and v == "all")]
        pairs += [("status", s) for s in self.statuses]
        return urlencode(pairs)


def clean_query(
    view: str | None,
    text: str | None,
    statuses: list[str],
    sort: str | None,
    direction: str | None,
    group: str | None = None,
) -> TrackerQuery:
    """Check the raw query parameters; anything unknown falls back to the default."""
    return TrackerQuery(
        view=view if view in dict(VIEWS) else "all",
        text=" ".join((text or "").split())[:100],
        statuses=tuple(s for s in statuses if s in APPLICATION_STATUSES),
        sort=sort if sort in SORTS else "company",
        descending=direction == "desc",
        group=group == "place",
    )


def _day(moment: datetime | None, zone: ZoneInfo) -> str:
    return moment.astimezone(zone).date().isoformat() if moment else ""


def to_rows(rows: list[TrackerRow], query: TrackerQuery, now: datetime) -> list[RowView]:
    """Turn data rows into table rows, sorted as asked."""
    zone = ZoneInfo(load_settings().timezone)
    views = [
        RowView(
            r.application_id,
            r.job_id,
            r.company,
            r.title,
            r.status,
            _day(r.applied_at, zone),
            _day(r.follow_up_due, zone),
            r.next_step or "",
            r.follow_up_due is not None
            and r.follow_up_due.astimezone(zone).date() <= now.astimezone(zone).date()
            and r.status not in CLOSED_STATUSES,
            r.location or "",
            r.posting_closed,
        )
        for r in rows
    ]
    key = {
        "company": lambda v: (v.company.casefold(), v.title.casefold()),
        "title": lambda v: (v.title.casefold(), v.company.casefold()),
        "status": lambda v: (list(APPLICATION_STATUSES).index(v.status), v.company.casefold()),
        "applied": lambda v: v.applied,
        "follow_up": lambda v: v.follow_up,
    }[query.sort]
    ordered = sorted(views, key=key, reverse=query.descending)
    if query.sort in ("applied", "follow_up"):  # rows without a date come last in both directions
        ordered.sort(key=lambda v: getattr(v, query.sort) == "")
    return ordered


def gather_tracker(session: Session, query: TrackerQuery, now: datetime) -> list[RowView]:
    """List the applications matching `query`."""
    rows = tracker_rows(session, query.view, query.text, query.statuses, now)
    return to_rows(rows, query, now)


def csv_for(session: Session, query: TrackerQuery, now: datetime) -> str:
    """Return the matching applications as CSV text, sorted as on the page (without its groups)."""
    zone = ZoneInfo(load_settings().timezone)
    rows = tracker_rows(session, query.view, query.text, query.statuses, now)
    by_id = {row.application_id: row for row in rows}
    return export_csv([by_id[v.application_id] for v in to_rows(rows, query, now)], zone)


def follow_up_from_text(text: str) -> datetime | None:
    """Read a date typed as YYYY-MM-DD (empty clears it) as the morning of that day, user time.

    A follow-up is due all day. The time is 08:00, not midnight, so that it stays on its day when
    the user changes the timezone: up to 8 hours west, or 15 east (CH-330).

    Raises `ValueError` for anything else, also for a year before 2000: a browser sends "0027" when
    only "27" is typed (CH-334).
    """
    text = text.strip()
    if not text:
        return None
    day = date.fromisoformat(text)
    if day.year < 2000:
        raise ValueError("the year is not written in full")
    zone = ZoneInfo(load_settings().timezone)
    return datetime.combine(day, time(8), tzinfo=zone).astimezone(UTC)


STATUS_CHOICES = [(s, STATUS_LABELS[s]) for s in APPLICATION_STATUSES]
VIEW_CHOICES = list(VIEWS)
