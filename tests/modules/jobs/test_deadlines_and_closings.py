"""Deadlines and closed postings are followed through (CH-296). Made-up jobs."""

from __future__ import annotations

import json
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Job, Source, utcnow
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import Router
from careerhub.llm.fake import FakeProvider
from careerhub.modules.jobs.applications import track, tracker_rows
from careerhub.modules.jobs.extract import (
    PROMPT_VERSION,
    build_request,
    extract_and_save,
    posting_hash,
)
from careerhub.modules.jobs.reactions import react
from careerhub.modules.jobs.store import NormalizedJob, only_visible_copies, store_jobs
from careerhub.modules.plan.weekly import build_tasks

SEEN = datetime(2027, 1, 12, 7, tzinfo=UTC)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def source(session: Session, kind: str, name: str = "Acme") -> Source:
    row = Source(kind=kind, name=name, url=f"{kind}/{name}", status="approved", config={})
    session.add(row)
    session.commit()
    return row


def posting(number: str, title: str = "Engineer", text: str = "Build.") -> NormalizedJob:
    return NormalizedJob("Acme", number, title, f"https://x.example/{number}", "Boston, MA", text)


def shown(session: Session) -> list[str]:
    query = only_visible_copies(select(Job).where(Job.status != "closed")).order_by(Job.id)
    return [job.title for job in session.scalars(query)]


@pytest.mark.parametrize(
    ("text", "posted", "answer", "kept"),
    [
        ("Apply by February 1.", date(2027, 1, 11), "2026-02-01", date(2027, 2, 1)),
        ("Apply by February 1.", None, "2026-02-01", date(2027, 2, 1)),
        ("Class of 2026 or 2027. Apply by February 1.", None, "2026-02-01", date(2027, 2, 1)),
        ("Apply by February 1.", date(2027, 1, 11), "2027-02-01", date(2027, 2, 1)),
        ("Apply by Dec. 15.", date(2026, 11, 20), "2026-12-15", date(2026, 12, 15)),
        ("Apply by January 5.", None, "2027-01-05", date(2027, 1, 5)),  # just passed: believed
        ("Apply by Feb 1st, 2026.", date(2027, 1, 11), "2026-02-01", date(2026, 2, 1)),
        ("Apply by 2/1/2026.", None, "2026-02-01", date(2026, 2, 1)),
        ("Apply by February 29.", date(2027, 1, 11), "2024-02-29", None),
        ("Rolling.", date(2027, 1, 11), None, None),
        # Edited after it closed: Greenhouse's posting date is the last edit (CH-303).
        ("Apply by December 15. EOE.", date(2026, 12, 21), "2026-12-15", date(2026, 12, 15)),
        ("Apply by December 31.", date(2027, 1, 3), "2026-12-31", date(2026, 12, 31)),
        # A guess that is a year too late comes back too, unless the posting names that month.
        ("Class of 2027. Apply by December 1.", date(2026, 10, 1), "2027-12-01", date(2026, 12, 1)),
        ("Apply by February 1.", date(2027, 1, 11), "2028-02-01", date(2027, 2, 1)),
        ("Open until September 2027.", date(2026, 8, 1), "2027-09-30", date(2027, 9, 30)),
        ("Apply by February 29.", date(2027, 12, 1), "2028-02-29", date(2028, 2, 29)),
        # A year is believed however it is written.
        *(
            (f"Closes {day}.", date(2026, 12, 22), "2026-02-03", date(2026, 2, 3))
            for day in (
                "03/02/2026",
                "3.2.2026",
                "3-Feb-2026",
                "2-3-2026",
                "2026/02/03",
                "2/3/26",
                "February 3,2026",
                "Feb.3, 2026",
                "2026-02-03T23:59:00Z",
                "Feb 3 (2026)",
                "February 3, 11:59 PM ET, 2026",
                "February 3 at 5 pm ET, 2026",
                "February 3rd, by 11:59 p.m., 2026",
            )
        ),
    ],
)
def test_a_deadline_without_a_year_is_the_next_one(
    session: Session, text: str, posted: date | None, answer: str | None, kept: date | None
) -> None:
    store_jobs(session, source(session, "greenhouse"), [posting("1", text=text)], SEEN)
    job = session.scalars(select(Job)).one()
    job.posted_on = posted
    model = FakeProvider("m", replies=[json.dumps({"deadline": answer})])
    fields = extract_and_save(session, Router([model]), job, ["m"])
    assert fields is not None and fields.deadline == kept
    assert job.structured_fields["fields"]["deadline"] == (kept.isoformat() if kept else None)


@pytest.mark.parametrize("board_first", [True, False])
def test_a_job_that_left_both_sites_does_not_live_on_as_the_search_sites_copy(
    session: Session, board_first: bool
) -> None:
    board, muse = source(session, "lever"), source(session, "themuse", "The Muse")

    def night(listed: list[NormalizedJob], found: list[NormalizedJob], day: int) -> None:
        now = SEEN + timedelta(days=day)
        store_jobs(session, board, listed, now)
        store_jobs(session, muse, found, now, partial=True)

    both = [posting("1"), posting("2", "Other")]
    if not board_first:
        store_jobs(session, muse, [posting("m1")], SEEN, partial=True)
    night(both, [posting("m1")], 0)
    assert shown(session) in (["Engineer", "Other"], ["Other", "Engineer"])
    night(both[1:], [posting("m1")], 1)  # still listed there: it stands in (ADR-0025)
    assert sorted(shown(session)) == ["Engineer", "Other"]
    night(both[1:], [], 2)
    assert shown(session) == ["Other"]
    night(both, [], 3)  # the company opens it again
    assert sorted(shown(session)) == ["Engineer", "Other"]


def test_a_search_sites_copy_still_stands_in_when_the_board_is_not_followed(
    session: Session,
) -> None:
    board, muse = source(session, "lever"), source(session, "themuse", "The Muse")
    store_jobs(session, board, [posting("1")], SEEN)
    store_jobs(session, muse, [posting("m1")], SEEN, partial=True)
    board.status = "disabled"
    session.commit()
    assert shown(session) == ["Engineer"]


def ranked(session: Session, number: int, score: float | None, deadline: date | None) -> Job:
    row = session.scalars(select(Source)).first() or source(session, "greenhouse")
    title = f"Role {number}"
    store_jobs(session, row, [posting(str(number), title)], utcnow(), close_missing=False)
    job = session.scalars(select(Job).where(Job.title == title)).one()
    job.structured_fields = {"fields": {"deadline": deadline.isoformat() if deadline else None}}
    if score is not None:
        session.add(Assessment(job_id=job.id, filter_passed=True, fit_score=score, explanation="x"))
    session.commit()
    return job


def test_the_plan_starts_with_the_jobs_you_chose(session: Session) -> None:
    now = datetime(2027, 1, 12, 15, tzinfo=UTC)
    for number in range(1, 8):
        ranked(session, number, 95 - number, None)
    closing = ranked(session, 8, 60, date(2027, 1, 15))
    unscored = ranked(session, 9, None, None)
    over = ranked(session, 10, None, date(2027, 1, 11))
    for job in (closing, unscored, over):
        react(session, job.id, "interested")
    apply = [t.title for t in build_tasks(session, UTC, now=now) if t.kind == "apply"]
    assert apply[:2] == ["Apply: Role 8 at Acme", "Apply: Role 9 at Acme"]
    assert apply[2:] == ["Apply: Role 1 at Acme", "Apply: Role 2 at Acme", "Apply: Role 3 at Acme"]


def test_the_tracker_says_when_a_posting_has_closed(session: Session) -> None:
    now = utcnow()
    wanted = ranked(session, 1, 90, (now + timedelta(days=2)).date())
    applied = ranked(session, 2, 90, None)
    track(session, wanted.id, "interested").created_at = now - timedelta(days=30)
    track(session, applied.id, "applied")
    assert [row.title for row in tracker_rows(session, "deadlines_week")] == ["Role 1"]
    wanted.status = applied.status = "closed"
    session.commit()
    rows = {row.title: row.posting_closed for row in tracker_rows(session)}
    assert rows == {"Role 1": True, "Role 2": False}  # applied: closing is no news
    assert tracker_rows(session, "deadlines_week") == []
    assert tracker_rows(session, "interested_stale") == []


def test_a_deadline_saved_with_the_wrong_year_is_repaired_once(session: Session) -> None:
    item = posting("1", text="Apply by February 1.")
    store_jobs(session, source(session, "greenhouse"), [item], SEEN)
    job = session.scalars(select(Job)).one()
    job.posted_on = date(2027, 1, 11)
    router = Router([FakeProvider("m", replies=[json.dumps({"deadline": "2027-02-01"})])])
    extract_and_save(session, router, job, ["m"])
    saved = {k: v for k, v in job.structured_fields.items() if k != "deadline_checked"}
    job.structured_fields = {**saved, "fields": {**saved["fields"], "deadline": "2026-02-01"}}
    session.commit()
    for edited in (date(2027, 1, 11), date(2027, 8, 1)):  # an edit much later moves nothing
        job.posted_on = edited
        assert extract_and_save(session, router, job, ["m"]) is None  # no model is asked
        assert job.structured_fields["fields"]["deadline"] == "2027-02-01"


def test_what_a_source_adds_at_the_end_survives_a_long_posting() -> None:
    text = "Build. " * 3000 + "\nCompensation: USD 1 to 2\nWorkplace: hybrid"
    prompt = build_request(Job(title="Engineer", raw_text=text), "Acme").prompt
    assert "Workplace: hybrid" in prompt and "Compensation: USD" in prompt and len(prompt) < 20_000


def test_a_job_chosen_at_two_sites_is_planned_once(session: Session) -> None:
    board, muse = source(session, "greenhouse"), source(session, "themuse", "The Muse")
    store_jobs(session, board, [posting("1", "Role 1")], utcnow())
    store_jobs(session, muse, [posting("m1", "Role 1")], utcnow(), partial=True)
    for job in session.scalars(select(Job)).all():
        react(session, job.id, "interested")
    assert len(build_tasks(session, UTC)) == 1


def test_the_repair_leaves_a_deadline_that_was_right_when_it_was_read(session: Session) -> None:
    item = posting("1", text="Apply by September 30.")
    store_jobs(session, source(session, "greenhouse"), [item], datetime(2026, 9, 1, tzinfo=UTC))
    job = session.scalars(select(Job)).one()
    job.posted_on = date(2027, 1, 20)  # edited long after it closed
    job.structured_fields = {
        "fields": {"deadline": "2026-09-30"},
        "prompt_version": PROMPT_VERSION,
        "text_sha256": posting_hash(job),
        "extracted_at": "2026-09-02T07:00:00+00:00",
    }
    session.commit()
    extract_and_save(session, Router([FakeProvider("m")]), job, ["m"])
    assert job.structured_fields["fields"]["deadline"] == "2026-09-30"


def test_a_long_run_of_spaces_is_read_quickly(session: Session) -> None:
    item = posting("1", text="Apply by Feb 1 at 5" + " " * 50_000 + "!")
    store_jobs(session, source(session, "greenhouse"), [item], SEEN)
    job = session.scalars(select(Job)).one()
    model = FakeProvider("m", replies=[json.dumps({"deadline": "2027-02-01"})])
    begin = time.perf_counter()
    extract_and_save(session, Router([model]), job, ["m"])
    assert time.perf_counter() - begin < 5


def test_the_open_copy_is_planned_when_the_other_ones_deadline_passed(session: Session) -> None:
    muse, board = source(session, "themuse", "The Muse"), source(session, "greenhouse")
    store_jobs(session, muse, [posting("m1", "Role 1")], utcnow(), partial=True)
    store_jobs(session, board, [posting("1", "Role 1")], utcnow())
    today = utcnow().date()
    for job, days in zip(session.scalars(select(Job).order_by(Job.id)).all(), (-9, 9), strict=True):
        deadline = str(today + timedelta(days=days))
        job.structured_fields = {"fields": {"deadline": deadline}}
        session.commit()
        react(session, job.id, "interested")
    assert len(build_tasks(session, UTC)) == 1
