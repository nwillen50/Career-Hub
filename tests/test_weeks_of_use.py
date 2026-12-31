"""Faults found by simulating three weeks of use (CH-360). Made-up data."""

from __future__ import annotations

from datetime import UTC
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import NormalizedJob, store_jobs
from careerhub.modules.jobs.applications import track, tracker_rows
from careerhub.modules.jobs.reactions import react
from careerhub.modules.plan.weekly import build_tasks
from careerhub.web.today import gather_today


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def source(session: Session, kind: str) -> Source:
    row = Source(kind=kind, name="Acme", url=f"https://{kind}.example/acme", status="approved")
    session.add(row)
    session.commit()
    return row


def list_jobs(session: Session, where: Source, *ids: str) -> list[Job]:
    """Store a listing of postings with one title and place; give each new one a score."""
    items = [
        NormalizedJob("Acme", n, "Engineer", f"https://e.x/{n}", "Boston, MA", f"Text {n}")
        for n in ids
    ]
    store_jobs(session, where, items, partial=where.kind == "themuse")
    for job in session.scalars(select(Job)):
        if not session.scalars(select(Assessment).where(Assessment.job_id == job.id)).first():
            session.add(
                Assessment(job_id=job.id, filter_passed=True, fit_score=80, explanation="F")
            )
    session.commit()
    found = {job.external_id: job for job in session.scalars(select(Job))}
    return [found[n] for n in ids]


def applications_planned(session: Session) -> list[int | None]:
    return [t.job_id for t in build_tasks(session, UTC) if t.kind == "apply"]


def test_turning_down_one_of_two_openings_leaves_the_other_on_today(session: Session) -> None:
    """The Muse had the first opening before the board, so its posting is that card's original."""
    (first,) = list_jobs(session, source(session, "themuse"), "m1")
    _, second = list_jobs(session, source(session, "greenhouse"), "b1", "b2")
    assert [e.job_id for e in gather_today(session).jobs] == [first.id, second.id]  # two cards
    react(session, second.id, "not_interested", "level")
    assert [e.job_id for e in gather_today(session).jobs] == [first.id]


def test_turning_down_one_of_two_openings_keeps_the_other_in_the_plan(session: Session) -> None:
    (first,) = list_jobs(session, source(session, "themuse"), "m1")
    _, second = list_jobs(session, source(session, "greenhouse"), "b1", "b2")
    react(session, first.id, "interested")
    assert first.id in applications_planned(session)
    react(session, second.id, "not_interested", "level")
    assert [(r.job_id, r.status) for r in tracker_rows(session)] == [(first.id, "interested")]
    assert applications_planned(session) == [first.id]


def test_a_repost_you_mark_interested_yourself_is_planned(session: Session) -> None:
    """Rejected the first time, then posted again; the user wants to try once more."""
    board = source(session, "greenhouse")
    (old,) = list_jobs(session, board, "b1")
    track(session, old.id, "rejected")
    list_jobs(session, board)  # taken down
    (again,) = list_jobs(session, board, "b2")
    track(session, again.id, "interested")
    assert applications_planned(session) == [again.id]


def test_a_repost_of_a_job_you_applied_to_stays_out_of_the_plan(session: Session) -> None:
    """Only the user's own word on the repost brings it back; the repost alone does not."""
    board = source(session, "greenhouse")
    (old,) = list_jobs(session, board, "b1")
    track(session, old.id, "applied")
    list_jobs(session, board)
    list_jobs(session, board, "b2")
    assert applications_planned(session) == []


def test_interest_in_a_copy_does_not_reopen_an_application(session: Session) -> None:
    """Applied through the board, "interested" on a search site: one job, and it is done."""
    (copy,) = list_jobs(session, source(session, "themuse"), "m1")
    (own,) = list_jobs(session, source(session, "greenhouse"), "b1")
    track(session, copy.id, "interested")
    track(session, own.id, "applied")
    assert applications_planned(session) == []
    assert gather_today(session).jobs == []
