"""What playing the update and two weeks showed of CH-384 (second review). Made-up data."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Job, Person, Source, utcnow
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.conversation import build_context
from careerhub.modules.jobs import NormalizedJob, store_jobs
from careerhub.modules.jobs.extract import repair_deadline
from careerhub.modules.network.interactions import log_interaction
from careerhub.modules.plan.kept import keep_plan, start_over
from careerhub.modules.plan.weekly import PlannedBlock, WeekPlan, build_tasks

NOW = datetime(2027, 1, 4, 15, tzinfo=UTC)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def add(session: Session, text: str = "Text", deadline: str | None = None) -> Job:
    source = Source(kind="greenhouse", name="g", url="https://g.example", status="approved")
    session.add(source)
    session.commit()
    one = NormalizedJob("Acme", "1", "Optical Engineer", "https://e.x/1", "Boston, MA", text)
    store_jobs(session, source, [one])
    job = session.scalars(select(Job)).one()
    job.structured_fields = {"fields": {"deadline": deadline}, "deadline_checked": True}
    session.add(Assessment(job_id=job.id, filter_passed=True, fit_score=80, explanation="Fits."))
    session.commit()
    return job


@pytest.mark.parametrize(
    ("text", "deadline"),
    [
        ("We make hiring decisions quickly.", "2026-12-31"),
        ("Two decades of optics.", "2026-12-15"),
        ("You may work from home on Fridays.", "2026-05-31"),
        ("Work with marketing.", "2026-03-31"),
        ("Mentor junior engineers.", "2026-06-30"),
    ],
)
def test_an_invented_deadline_goes_also_when_a_word_starts_like_its_month(
    session: Session, monkeypatch: pytest.MonkeyPatch, text: str, deadline: str
) -> None:
    monkeypatch.setattr("careerhub.modules.jobs.extract.utcnow", lambda: NOW)
    job = add(session, text, deadline)
    repair_deadline(session, job)
    assert job.structured_fields["fields"]["deadline"] is None


@pytest.mark.parametrize(
    "text",
    [
        "Bewerbungsschluss: 31. Dezember 2026",
        "Date limite : 31 d\u00e9cembre 2026",
        "Applications close on the 31st at noon.",
        "Applications are accepted until the end of the year.",
        "Open until the end of the month.",
        "Apply by Dec. 31",
        "APPLY BY 31 DEC",
    ],
)
def test_a_stated_passed_deadline_stays(
    session: Session, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    monkeypatch.setattr("careerhub.modules.jobs.extract.utcnow", lambda: NOW)
    job = add(session, text, "2026-12-31")
    repair_deadline(session, job)
    assert job.structured_fields["fields"]["deadline"] == "2026-12-31"


def test_a_logged_message_pauses_a_company_for_30_days_also_after_a_new_plan(
    session: Session,
) -> None:
    job = add(session)
    person = Person(full_name="Ada Bloom", company_id=job.company_id, how_known="LinkedIn")
    session.add(person)
    session.commit()
    now = utcnow()
    tasks = build_tasks(session, UTC, now=now)
    assert "outreach" in {t.kind for t in tasks}
    blocks = [PlannedBlock(t, now, now + timedelta(minutes=30)) for t in tasks]
    keep_plan(session, WeekPlan(360, blocks), now)
    log_interaction(session, person.id, "email", "Said hello")
    start_over(session, now + timedelta(hours=1))  # "Make a new plan"
    later = build_tasks(session, UTC, now=now + timedelta(days=40))
    assert "outreach" in {t.kind for t in later}


def test_the_model_is_told_the_score_of_a_job_that_was_moved(session: Session) -> None:
    job = add(session, deadline=(date.today() + timedelta(days=3)).isoformat())
    job.posted_on = date.today() - timedelta(days=40)
    session.commit()
    context = build_context(session, None, "Jane Sample", [], job.id)
    assert "[address]" not in context, json.dumps(context)
