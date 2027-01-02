"""Faults seen by playing ten days with 150 postings (CH-384). Made-up data."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.localtime import user_day
from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Job, Person, Source, utcnow
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import Router
from careerhub.llm.fake import FakeProvider
from careerhub.modules.jobs import NormalizedJob, store_jobs
from careerhub.modules.jobs.applications import tracker_rows
from careerhub.modules.jobs.extract import extract_and_save
from careerhub.modules.jobs.reactions import react
from careerhub.modules.network.interactions import log_interaction
from careerhub.modules.plan.kept import keep_plan, kept_blocks
from careerhub.modules.plan.weekly import PlannedBlock, WeekPlan, build_tasks
from careerhub.web.app import create_app
from careerhub.web.today import gather_today


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def post(session: Session, kind: str, listed: bool = True) -> Job:
    """Store what one source lists tonight (one job, or nothing), with a good score."""
    source = session.scalars(select(Source).where(Source.kind == kind)).first()
    if source is None:
        source = Source(kind=kind, name=kind, url=f"https://{kind}.example", status="approved")
        session.add(source)
        session.commit()
    job = NormalizedJob("Acme", kind, "Optical Engineer", "https://e.x/1", "Boston, MA", "Text")
    store_jobs(session, source, [job] if listed else [], partial=kind == "themuse")
    row = session.scalars(select(Job).where(Job.source_id == source.id)).one()
    if session.scalar(select(Assessment.id).where(Assessment.job_id == row.id)) is None:
        session.add(Assessment(job_id=row.id, filter_passed=True, fit_score=80, explanation="F"))
    session.commit()
    return row


def test_a_job_the_company_took_down_says_so(session: Session) -> None:
    post(session, "greenhouse")
    post(session, "themuse")
    (card,) = gather_today(session).jobs
    assert not any("no longer lists" in note for note in card.footnotes)
    post(session, "greenhouse", listed=False)
    post(session, "themuse")
    (card,) = gather_today(session).jobs
    assert any("no longer lists this job" in note for note in card.footnotes)


def read(session: Session, job: Job, text: str, deadline: str) -> str | None:
    """Return the deadline saved when a model answers `deadline` for a posting that is `text`."""
    job.raw_text, job.structured_fields = text, {}
    session.commit()
    answer = json.dumps({"level": "new_grad", "locations": ["Boston, MA"], "deadline": deadline})
    extract_and_save(session, Router([FakeProvider("m", replies=[answer])]), job, ["m"])
    return job.structured_fields["fields"]["deadline"]  # type: ignore[no-any-return]


def test_a_passed_deadline_that_the_posting_never_names_is_no_deadline(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2027, 1, 4, 15, tzinfo=UTC)
    monkeypatch.setattr("careerhub.modules.jobs.extract.utcnow", lambda: now)
    job = post(session, "greenhouse")
    job.first_seen_at = now - timedelta(days=20)
    assert read(session, job, "Applications close January 15, 2027.", "2026-12-31") is None
    for text in (
        "Applications close December 31, 2026.",
        "Applications close at the end of December.",
        "Apply by 12/31.",
        "Bewerbungsschluss: 31.12.2026",
    ):
        assert read(session, job, text, "2026-12-31") == "2026-12-31", text
    # One still to come does no harm, and may be in words: "in two weeks".
    assert read(session, job, "Applications close in two weeks.", "2027-01-18") == "2027-01-18"


def test_a_message_you_logged_finishes_its_block_in_the_plan(session: Session) -> None:
    job = post(session, "greenhouse")
    person = Person(full_name="Ada Bloom", company_id=job.company_id, how_known="LinkedIn")
    session.add(person)
    session.commit()
    log_interaction(session, person.id, "email", "Long ago", utcnow() - timedelta(days=60))
    now = utcnow()
    tasks = build_tasks(session, UTC, now=now)
    blocks = [
        PlannedBlock(task, now + timedelta(hours=i), now + timedelta(hours=i, minutes=30))
        for i, task in enumerate(tasks)
    ]
    keep_plan(session, WeekPlan(360, blocks), now)

    def states() -> dict[str, str]:
        return {kept.block.kind: kept.state for kept in kept_blocks(session, utcnow())}

    assert states() == {"apply": "open", "outreach": "open"}
    log_interaction(session, person.id, "linkedin", "Asked Ada about the team")
    assert states() == {"apply": "open", "outreach": "done"}
    app = create_app("t", 8000, lambda: True, session_factory(session.get_bind()))
    page = TestClient(app, base_url="http://127.0.0.1:8000")
    page.get("/?t=t")
    assert "you logged a contact there" in page.get("/plan").text


@pytest.mark.parametrize(("days", "shown"), [(0, 1), (7, 1), (8, 0)])
def test_today_and_the_tracker_count_the_same_week(session: Session, days: int, shown: int) -> None:
    job = post(session, "greenhouse")
    due: date = user_day(utcnow()) + timedelta(days=days)
    job.structured_fields = {"fields": {"deadline": due.isoformat()}}
    session.commit()
    react(session, job.id, "interested")
    assert len(gather_today(session).deadlines) == shown
    assert len(tracker_rows(session, "deadlines_week")) == shown
