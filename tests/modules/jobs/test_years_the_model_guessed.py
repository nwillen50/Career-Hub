"""A year the posting doesn't give is worked out, not taken from the model (CH-327)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Job
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import Router
from careerhub.llm.fake import FakeProvider
from careerhub.modules.jobs.extract import _deadline_year, extract_and_save
from careerhub.modules.jobs.manual import add_job
from careerhub.modules.jobs.scoring import facts_line

SEEN = date(2026, 12, 28)


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    with session_factory(engine)() as opened:
        yield opened


@pytest.mark.parametrize(
    ("day", "read", "posted", "right"),
    [
        ("October 10", date(2026, 10, 10), date(2026, 12, 1), 2026),
        # Posted last fall and still open: the next January is meant, not the last.
        ("January 15", date(2026, 1, 15), date(2025, 10, 1), 2027),
        ("January 15", date(2025, 1, 15), date(2026, 12, 20), 2027),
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
    ("day", "edited", "right"),
    [
        # An edit moves the board's date; the deadline it still gives has passed all the same.
        ("October 10", date(2027, 1, 12), "2026-10-10"),
        ("October 10", date(2027, 3, 30), "2026-10-10"),
        # The posting is used again: with the same day a year later, or with a new day.
        ("October 10", date(2027, 8, 15), "2027-10-10"),
        ("September 1", date(2027, 1, 12), "2027-09-01"),
    ],
)
def test_an_edit_does_not_reopen_a_passed_deadline(
    session: Session, day: str, edited: date, right: str
) -> None:
    job = add_job(session, "https://example.com/1", "Acme", "Engineer", "Apply by October 10.").job
    job.first_seen_at, job.posted_on = datetime(2026, 12, 28, 12, tzinfo=UTC), date(2026, 12, 1)
    answers = [{"deadline": "2026-10-10"}, {"deadline": right.replace("2027", "2026")}]
    router = Router([FakeProvider("m", replies=[json.dumps(answer) for answer in answers])])
    extract_and_save(session, router, job, ["m"])
    assert job.structured_fields["fields"]["deadline"] == "2026-10-10"
    job.posted_on, job.raw_text = edited, f"Apply by {day}. Great team."
    extract_and_save(session, router, job, ["m"])
    assert job.structured_fields["fields"]["deadline"] == right


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("New graduates start on July 6.", False),
        ("New graduates start on July 6, 2025.", True),
        ("Our Summer '25 class starts on July 6.", True),
        ("Our 2024/25 class starts on July 6.", True),
        ("Starts 7/6/25.", True),
        ("Start date: 2025/07/06", True),
        ("Start: 2025/2026 academic year", True),
        ("Starts July 6. Posted 1/25/2026.", False),
    ],
)
def test_a_start_year_the_posting_does_not_give_is_no_fact(text: str, shown: bool) -> None:
    fields = {"fields": {"start_date": "2025-07-06"}}
    job = Job(title="Engineer", raw_text=text, structured_fields=fields)
    assert ("2025-07-06" in facts_line(job)) is shown
