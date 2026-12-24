"""A close deadline moves a job up a little (CH-243, ADR-0049)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import test_age
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_age import seed, titles

from careerhub.core.models import Job
from careerhub.core.settings import Settings, save_settings
from careerhub.modules.jobs.age import days_left, stated_date
from careerhub.modules.jobs.scoring import current_rank_adjustments, ranked_jobs
from careerhub.web.shortlist import gather_shortlist

NEW_YORK = ZoneInfo("America/New_York")
# 9 p.m. on Dec 22 in New York, when UTC is already Dec 23.
NOW = datetime(2026, 12, 23, 2, 0, tzinfo=UTC)

session = test_age.session  # the same empty database


def set_deadlines(session: Session, deadlines: dict[str, str]) -> None:
    for job in session.scalars(select(Job)):
        job.structured_fields = {"fields": {"deadline": deadlines.get(job.external_id)}}
    session.commit()


@pytest.mark.parametrize(
    "deadline, left",
    [
        ("2026-12-22", 0),  # today for the user, though yesterday in UTC
        ("2026-12-23", 1),
        ("2026-12-29", 7),
        ("2026-12-21", None),  # passed
        (None, None),
        ("soon", None),
    ],
)
def test_days_left_counts_the_users_days(deadline: str | None, left: int | None) -> None:
    job = Job(structured_fields={"fields": {"deadline": deadline}})
    assert days_left(job, NOW, NEW_YORK) == left
    assert days_left(Job(structured_fields={}), NOW, NEW_YORK) is None


def test_a_close_deadline_is_a_nudge_not_a_jump(session: Session) -> None:
    ages = dict.fromkeys(("best", "closing", "far", "poor"), 1)
    seed(session, ages, {"best": 91.0, "closing": 90.9, "far": 90.0, "poor": 60.0})
    soon = "2026-12-24"
    set_deadlines(session, {"closing": soon, "far": "2027-03-01", "poor": soon})
    rows = ranked_jobs(session, now=NOW, **current_rank_adjustments())
    assert titles(rows) == ["Job closing", "Job best", "Job far", "Job poor"]
    assert {job.title: found.fit_score for job, found in rows}["Job closing"] == 90.9
    save_settings(Settings(urgency_bonus_points=0))
    assert titles(ranked_jobs(session, now=NOW, **current_rank_adjustments()))[0] == "Job best"


@pytest.mark.parametrize(
    "deadline, bonus, note",
    [
        ("2026-12-22", 5, "The application deadline is today, so it ranks a little higher"),
        ("2026-12-23", 5, "The application deadline is tomorrow, so it ranks a little higher"),
        ("2026-12-25", 0, "The application deadline is in 3 days"),
        ("2027-02-01", 5, None),
        ("2026-12-01", 5, "The application deadline (Dec 1) has passed"),
    ],
)
def test_the_card_says_why_it_moved(
    session: Session, tmp_path: Path, deadline: str, bonus: float, note: str | None
) -> None:
    save_settings(Settings(urgency_bonus_points=bonus))
    seed(session, {"a": 1}, {"a": 80.0})
    set_deadlines(session, {"a": deadline})
    notes = gather_shortlist(session, now=NOW).entries[0].footnotes
    assert [line for line in notes if "deadline" in line] == ([note] if note else [])


def test_a_job_posted_today_says_so_all_evening(session: Session) -> None:
    """At 9 p.m. in New York the card said "Posted 1 day ago", because UTC was already tomorrow."""
    seed(session, {"dated": 0, "undated": 0}, {"dated": 80.0, "undated": 70.0})
    for job in session.scalars(select(Job)):
        job.first_seen_at = datetime(2026, 12, 22, 15, tzinfo=UTC)
        job.raw_payload = {"publishedAt": "2026-12-22"} if job.external_id == "dated" else {}
    session.commit()
    for entry in gather_shortlist(session, now=NOW).entries:
        # Only the source can say when a job was posted; otherwise the card says when it was found.
        expected = "Posted today" if entry.title == "Job dated" else "First seen today"
        assert entry.footnotes[0] == expected


@pytest.mark.parametrize(
    "posted, day",
    [
        ("2026-12-23T01:30:00+00:00", "2026-12-22"),  # 8:30 p.m. the day before in New York
        (1_766_453_400_000 + 365 * 86_400_000, "2026-12-22"),  # the same moment, as Lever sends it
        ("2026-12-22T21:00:00-05:00", "2026-12-22"),
        ("2026-12-22", "2026-12-22"),  # a plain date is that date everywhere
        ("2026-12-22T00:00:00Z", "2026-12-22"),  # and so is one written as midnight
    ],
)
def test_a_posting_time_counts_as_the_users_day(posted: object, day: str) -> None:
    found = stated_date({"publishedAt": posted}, NEW_YORK)
    assert found is not None and found.isoformat() == day
