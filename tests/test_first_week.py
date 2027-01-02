"""Defects found by rehearsing an upgrade and the first week of nights. Made-up data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import _config, migrate
from careerhub.core.models import Assessment, Job, Person, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.settings import Settings
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import NormalizedJob, store_jobs
from careerhub.modules.jobs.extract import _deadline_year
from careerhub.modules.jobs.store import only_visible_copies
from careerhub.modules.network import import_alumni
from careerhub.modules.plan import IcsCalendar, suggest_week

NY = ZoneInfo("America/New_York")
MONDAY = datetime(2026, 12, 28, 13, 0, tzinfo=UTC)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def add(session: Session, kind: str, external_id: str, place: str = "Boston, MA") -> Job:
    source = Source(kind=kind, name=kind, url=f"https://{kind}.example", status="approved")
    session.add(source)
    session.flush()
    posting = NormalizedJob("Acme", external_id, "Engineer", "https://e.com/1", place, "Build.")
    store_jobs(session, source, [posting], partial=kind == "themuse")
    return session.scalars(select(Job).where(Job.external_id == external_id)).one()


def test_a_deadline_of_the_year_9999_does_not_break_the_plan(session: Session) -> None:
    """ "Open until filled" is often written as 9999-12-31, which has no UTC time in New York."""
    job = add(session, "greenhouse", "1")
    job.structured_fields = {"fields": {"deadline": "9999-12-31"}}
    session.add(Assessment(job_id=job.id, filter_passed=True, fit_score=80.0))
    session.commit()
    plan = suggest_week(session, Settings(), 5, MONDAY)
    assert [block.task.title for block in plan.blocks] == ["Apply: Engineer at Acme"]


@pytest.mark.parametrize("end", ["DTEND:99991231T235959Z", "DTEND;VALUE=DATE:99991231"])
def test_a_calendar_event_that_never_ends_does_not_hide_the_others(end: str) -> None:
    start = end.replace("DTEND", "DTSTART").replace("99991231", "20261201")
    text = "\r\n".join(
        ["BEGIN:VCALENDAR", "VERSION:2.0", "BEGIN:VEVENT", "UID:1", start, end, "END:VEVENT"]
        + ["BEGIN:VEVENT", "UID:2", "DTSTART:20261228T150000Z", "DTEND:20261228T160000Z"]
        + ["END:VEVENT", "END:VCALENDAR", ""]
    )
    busy = IcsCalendar(text, NY).busy(MONDAY, MONDAY + timedelta(days=7))
    assert [(b.start.hour, b.end.hour) for b in busy] == [(15, 16)]


def test_an_upgrade_links_two_postings_of_one_job(session: Session) -> None:
    """The old version compared all places, so a search site's copy was a job of its own."""
    board, search = (
        add(session, "ashby", "a1"),
        add(session, "themuse", "m1", "Boston, MA; Austin, TX"),
    )
    search.duplicate_of_id, search.dedupe_key = None, "of all places"
    session.commit()
    config = _config()
    engine = session.get_bind()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "a4d27c81e6b3")
    migrate(engine)  # type: ignore[arg-type]
    session.expire_all()
    assert session.scalars(only_visible_copies(select(Job))).all() == [board]


@pytest.mark.parametrize("placeholder", ["1970-01-01", "0001-01-01"])
def test_a_placeholder_date_is_not_turned_into_a_deadline(
    session: Session, placeholder: str
) -> None:
    job = add(session, "greenhouse", "1")
    assert _deadline_year(job, datetime.fromisoformat(placeholder).date()) is None


def test_an_excel_error_is_not_an_employer(session: Session, tmp_path: Path) -> None:
    path = tmp_path / "alumni.csv"
    path.write_text("Name,Company\nAda Sample,#N/A\nBen Example,#REF!\nCy Test,Acme\n")
    report = import_alumni(session, path, "Tufts")
    assert (report.created, report.skipped, report.skipped_for) == (1, 2, ("company",))
    assert session.scalars(select(Person.full_name)).all() == ["Cy Test"]
