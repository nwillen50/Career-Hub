"""How old a posting is (CH-81): the source's posting date when it gives one, else first seen.

Every source names its date differently, so `posting_date` looks in the saved record for the field
each system uses. The age only ever shows as a footnote and gently lowers the ranking after
`stale_after_days`. `days_left` counts down to a posting's deadline (CH-243). A job is never hidden
for its age (closed postings are handled by ingest).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, tzinfo

from careerhub.core.models import Job

#: The date field each system offers, best first, in a job's saved record (`raw_payload`).
#: Greenhouse's public board gives `first_published` on some boards and `updated_at` (the last edit)
#: on all of them; Lever `createdAt` (milliseconds); Ashby `publishedAt`; The Muse
#: `publication_date`.
DATE_FIELDS = ("first_published", "publishedAt", "publication_date", "createdAt", "updated_at")


def _day(moment: datetime, zone: tzinfo) -> date:
    """Return the day of `moment` in `zone`. Exact midnight means the source gave only a date."""
    if moment.tzinfo is None or moment.time() == time(0):
        return moment.date()
    return moment.astimezone(zone).date()


def _parse(value: object, zone: tzinfo = UTC) -> date | None:
    """Read a date from an ISO text or a millisecond/second timestamp; None if it can't be read."""
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, int | float):
            seconds = value / 1000 if value > 1e11 else value
            return _day(datetime.fromtimestamp(seconds, UTC), zone)
        if isinstance(value, str) and value.strip():
            return _day(datetime.fromisoformat(value.strip().replace("Z", "+00:00")), zone)
    except (ValueError, OverflowError, OSError):
        return None
    return None


def days_left(job: Job, now: datetime, zone: tzinfo) -> int | None:
    """Return the days until the posting's application deadline, counted in the user's days.

    0 means today; None when no deadline was read from the posting or it has passed.
    """
    fields = (job.structured_fields or {}).get("fields") or {}
    deadline = _parse(fields.get("deadline"))
    if deadline is None:
        return None
    left = (deadline - now.astimezone(zone).date()).days
    return left if left >= 0 else None


def deadline_passed(job: Job, now: datetime, zone: tzinfo) -> bool:
    """Say whether the posting's application deadline was before today, by the user's day."""
    deadline = _parse(((job.structured_fields or {}).get("fields") or {}).get("deadline"))
    return deadline is not None and deadline < now.astimezone(zone).date()


#: No open job was posted before this. Some systems write "no date" as year 1 or 1970 (CH-326).
EARLIEST = date(2000, 1, 1)


def stated_date(payload: object, zone: tzinfo = UTC) -> date | None:
    """Return the posting date in a source's record, or None if it has none (or a future one).

    A record with a time counts as the day it was in `zone`.
    """
    record = payload if isinstance(payload, dict) else {}
    now = datetime.now(UTC)
    # East of UTC the user's day is already tomorrow's; west of it, a plain date may be.
    latest = max(now.date(), now.astimezone(zone).date())
    for key in DATE_FIELDS:
        found = _parse(record.get(key), zone)
        if found is not None and EARLIEST <= found <= latest:
            return found
    return None


def posting_date(job: Job, zone: tzinfo = UTC) -> tuple[date, str]:
    """Return (the posting's date, where it came from: "source" or "first seen").

    Both are days in `zone`.
    """
    stated = stated_date(job.raw_payload, zone)
    return (
        (stated, "source") if stated else (job.first_seen_at.astimezone(zone).date(), "first seen")
    )


def age_days(job: Job, now: datetime, zone: tzinfo = UTC) -> int:
    """Return how many whole days old the posting is on `now`, in `zone`'s days (never negative)."""
    return max(0, (now.astimezone(zone).date() - posting_date(job, zone)[0]).days)
