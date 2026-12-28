"""A year the posting doesn't give is worked out, not taken from the model (CH-327)."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from careerhub.core.models import Job
from careerhub.modules.jobs.extract import _deadline_year
from careerhub.modules.jobs.scoring import facts_line

SEEN = date(2026, 12, 28)


@pytest.mark.parametrize(
    ("day", "read", "posted", "right"),
    [
        # A January edit moves the board's date; the fall deadline has still passed.
        ("October 10", date(2026, 10, 10), date(2027, 1, 12), 2026),
        ("October 10", date(2026, 10, 10), date(2026, 12, 1), 2026),
        # Posted last fall and still open: the next January is meant, not the last.
        ("January 15", date(2026, 1, 15), date(2025, 10, 1), 2027),
        ("January 15", date(2025, 1, 15), date(2026, 12, 20), 2027),
        # The same posting used again a year later has a new deadline.
        ("October 10", date(2026, 10, 10), date(2027, 8, 15), 2027),
        ("December 20", date(2026, 12, 20), date(2026, 12, 1), 2026),
        ("January 5", date(2026, 1, 5), SEEN, 2027),
    ],
)
def test_a_deadline_without_a_year_across_new_year(
    day: str, read: date, posted: date, right: int
) -> None:
    seen = datetime(SEEN.year, SEEN.month, SEEN.day, 12, tzinfo=UTC)
    text = f"Apply by {day}."
    job = Job(title="Engineer", raw_text=text, posted_on=posted, first_seen_at=seen)
    assert _deadline_year(job, read) == read.replace(year=right)


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("New graduates start on July 6.", False),
        ("New graduates start on July 6, 2025.", True),
        ("Our Summer '25 class starts on July 6.", True),
    ],
)
def test_a_start_year_the_posting_does_not_give_is_no_fact(text: str, shown: bool) -> None:
    fields = {"fields": {"start_date": "2025-07-06"}}
    job = Job(title="Engineer", raw_text=text, structured_fields=fields)
    assert ("2025-07-06" in facts_line(job)) is shown
