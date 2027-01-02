"""What a second review found in the plan, Today, boards and schools (CH-382). Made-up data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Job, Person, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.settings import Settings
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.applications import track
from careerhub.modules.jobs.find_boards import _read_answer, candidate_tokens
from careerhub.modules.jobs.store import NormalizedJob, store_jobs
from careerhub.modules.network.alumni import import_alumni
from careerhub.modules.network.schools import same_school
from careerhub.modules.plan.suggest import suggest_week
from careerhub.web.today import gather_today

NOW = datetime(2026, 10, 21, 13, tzinfo=UTC)


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    session = session_factory(engine)()
    for kind in ("greenhouse", "lever", "themuse"):
        session.add(Source(kind=kind, name=kind, url=kind, status="approved"))
    session.commit()
    return session


def put(db: Session, kind: str, ids: str, days_ago: int) -> None:
    jobs = [
        NormalizedJob("Acme", i, "Software Engineer", f"https://x.com/{i}", "Boston, MA")
        for i in ids
    ]
    source = db.query(Source).filter_by(kind=kind).one()
    store_jobs(db, source, jobs, NOW - timedelta(days=days_ago), partial=kind == "themuse")


def due(db: Session, name: str, day: str, score: float | None = 80) -> Job:
    job = db.query(Job).filter_by(external_id=name).one()
    job.structured_fields = {"fields": {"deadline": day}}
    db.add(Assessment(job_id=job.id, filter_passed=True, fit_score=score))
    db.commit()
    return job


@pytest.mark.parametrize("first", ["themuse", "lever"])
def test_second_opening_keeps_its_deadline(db: Session, first: str) -> None:
    put(db, first, "M", 3)
    put(db, "greenhouse", "AB", 2)
    for name, day in (("M", "2026-10-23"), ("A", "2026-10-23"), ("B", "2026-10-25")):
        due(db, name, day)
    assert [d.when.day for d in gather_today(db, NOW).deadlines] == [23, 25]


def test_the_earlier_of_two_dates_is_shown(db: Session) -> None:
    put(db, "greenhouse", "A", 3)
    put(db, "lever", "L", 2)
    for name, day in (("A", "2026-10-25"), ("L", "2026-10-23")):
        track(db, due(db, name, day, None).id, "interested", now=NOW)
    assert [d.when.day for d in gather_today(db, NOW).deadlines] == [23]


def test_both_chosen_openings_are_planned_without_a_score(db: Session) -> None:
    """The old code failed this too."""
    put(db, "themuse", "M", 3)
    put(db, "greenhouse", "AB", 2)
    due(db, "A", "2026-10-25", None)
    jobs = [due(db, name, "2026-10-25", None) for name in "MB"]
    for job in jobs:
        track(db, job.id, "interested", now=NOW)
    plan = suggest_week(db, Settings(timezone="America/New_York"), 8, NOW)
    assert {block.task.job_id for block in plan.blocks} == {job.id for job in jobs}


def test_a_trademark_sign_is_no_letters() -> None:
    assert candidate_tokens("Acme\u2122")[0] == "acme"
    hit = _read_answer("lever", "notion", "Notion", [{"text": "Notion\u2122 builds tools"}])
    assert hit is not None and hit.verified
    jobs = {"jobs": [{"company_name": "Acme\u2122"}]}
    hit = _read_answer("greenhouse", "acme", "Acme", jobs)
    assert hit is not None and hit.verified


def test_someone_saved_under_na_still_moves(db: Session, tmp_path: Path) -> None:
    """Saved by the version before: its tag was "alumni: N/A"."""
    head = "Name,Employer,Title,Club,Email\n"
    path = tmp_path / "a.csv"
    path.write_text(head + "Ada Sample,Acme,Engineer,N/A,ada@example.org\n")
    import_alumni(db, path, "Northfield College")
    db.query(Person).one().how_known = "alumni: N/A"
    db.commit()
    path.write_text(head + "Ada Sample,Beta,Lead,N/A,ada@example.org\n")
    import_alumni(db, path, "Northfield College")
    assert db.query(Person).one().company.name == "Beta"


@pytest.mark.parametrize("place", ["York", "Lincoln"])
def test_university_written_last(place: str) -> None:
    assert same_school([f"{place}, University of"], [f"University of {place}"])
    assert not same_school([f"{place}, University of"], [f"{place} University"])
