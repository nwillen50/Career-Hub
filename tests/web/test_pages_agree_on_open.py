"""A job whose copy at another source is still listed is open on every page (CH-360)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.core.localtime import user_day
from careerhub.core.migrate import migrate
from careerhub.core.models import Job, Source, utcnow
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import NormalizedJob, store_jobs
from careerhub.modules.jobs.applications import track, tracker_rows
from careerhub.web.job_detail import gather_job
from careerhub.web.today import gather_today

OTHER = NormalizedJob("Acme Robotics", "o1", "Analyst", "https://e.x/o1", "Boston, MA", "t")


def engineer(number: str) -> NormalizedJob:
    """The same opening, as the board lists it under `number`."""
    link = f"https://e.x/{number}"
    return NormalizedJob("Acme Robotics", number, "Engineer", link, "Boston, MA", "t")


def a_source(session: Session, kind: str) -> Source:
    row = Source(kind=kind, name=kind, url=f"https://{kind}.example", status="approved")
    session.add(row)
    session.commit()
    return row


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


@pytest.fixture
def board(session: Session) -> Source:
    return a_source(session, "lever")


def tracked_with_a_deadline(session: Session, board: Source) -> Job:
    """A job the user means to apply to, due in two days."""
    store_jobs(session, board, [OTHER, engineer("p1")])
    job = session.query(Job).filter_by(external_id="p1").one()
    due = user_day(utcnow()) + timedelta(days=2)
    job.structured_fields = {"fields": {"deadline": due.isoformat()}}
    track(session, job.id, "interested")
    session.commit()
    return job


def test_a_job_open_at_another_source_is_open_on_its_page_and_keeps_its_deadline(
    session: Session, board: Source
) -> None:
    job = tracked_with_a_deadline(session, board)
    store_jobs(session, a_source(session, "greenhouse"), [engineer("p2")])
    store_jobs(session, board, [OTHER])
    assert job.status == "closed"
    assert [row.posting_closed for row in tracker_rows(session)] == [False]

    detail = gather_job(session, job.id)
    assert detail is not None
    assert "closed" not in (detail.status or "")
    assert detail.link == "https://e.x/p2"  # the closed one leads nowhere now
    deadlines = gather_today(session).deadlines
    assert [(d.title, d.link) for d in deadlines] == [("Engineer", "https://e.x/p2")]


def test_a_job_that_is_really_over_says_so_and_has_no_deadline_on_today(
    session: Session, board: Source
) -> None:
    job = tracked_with_a_deadline(session, board)
    store_jobs(session, board, [OTHER])
    assert [row.posting_closed for row in tracker_rows(session)] == [True]

    detail = gather_job(session, job.id)
    assert detail is not None
    assert "the posting has closed" in (detail.status or "")
    assert detail.link == "https://e.x/p1"
    assert gather_today(session).deadlines == []
