"""One job on two sites is one job, however each spells its place (CH-383). Made-up data."""

from __future__ import annotations

import importlib
from datetime import UTC, timedelta
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import _config, migrate
from careerhub.core.models import Assessment, Job, Source, utcnow
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import NormalizedJob, store_jobs
from careerhub.modules.jobs.applications import track
from careerhub.modules.jobs.manual import add_job
from careerhub.modules.jobs.reactions import react
from careerhub.modules.jobs.store import first_place
from careerhub.modules.plan.weekly import build_tasks
from careerhub.web.today import gather_today

SAME = [
    ("Waltham, Massachusetts, United States", "Waltham, MA"),
    ("Boston, MA, USA", "Boston, MA"),
    ("Boston", "Boston, MA"),
    ("Boston, MA (Hybrid)", "Boston, MA"),
    ("Hybrid - Boston, Massachusetts", "Boston, MA; New York, NY"),
    ("New York City", "New York, NY"),
    ("New York, New York, United States", "NYC"),
    ("Remote (US)", "Flexible / Remote"),
    ("Remote", "Flexible / Remote"),
    ("Remote - United States", "Remote, USA"),
    ("Boston, MA | New York, NY", "Boston, MA"),
    ("Cambridge, MA / Remote", "Cambridge, Massachusetts"),
    ("Washington, D.C.", "Washington, DC"),
    ("Washington D.C.", "Washington, DC"),
    ("Boston Massachusetts", "Boston, MA"),
    ("Charleston West Virginia", "Charleston, WV"),
    ("San Juan, Puerto Rico", "San Juan, PR"),
    ("USA", "United States"),
    ("United States - Boston, MA", "Boston, MA"),
    ("United States | Boston, MA", "Boston, MA"),
    ("Hybrid | Boston, MA", "Boston, MA"),
    ("MA - Boston", "Boston, MA"),
    ("London, UK", "London, United Kingdom"),
    ("Saint Louis, MO", "St. Louis, Missouri"),
    ("Remote within the US", "Remote"),
    ("Remote / Canada", "Remote - Canada"),
    ("Washington, DC", "Washington, District of Columbia"),
    ("M\u00fcnchen, Germany", "Munchen, Germany"),
]
DIFFERENT = [
    ("Portland, ME", "Portland, OR"),
    ("Cambridge, MA", "Cambridge, United Kingdom"),
    ("Springfield", "Springfield, MA"),
    ("Remote", "Remote - Germany"),
    ("Remote", "Boston, MA"),
    ("Remote / Canada", "Flexible / Remote"),
    ("Remote | Germany", "Remote | New York, NY"),
    ("Remote | Canada", "Canada"),
    ("Hybrid | Boston, MA", "Hybrid | New York, NY"),
    ("United States | Boston, MA", "United States | New York, NY"),
    ("Tbilisi, Georgia", "Atlanta, Georgia"),
    ("Washington, DC", "Seattle, Washington"),
    ("New York, NY", "Albany, New York"),
    ("United States", "Remote"),
    ("Hybrid", "Remote"),
]


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


@pytest.mark.parametrize(("one", "other"), SAME)
def test_one_place_has_one_key(one: str, other: str) -> None:
    assert first_place(one) == first_place(other)


@pytest.mark.parametrize(("one", "other"), DIFFERENT)
def test_two_places_have_two(one: str, other: str) -> None:
    assert first_place(one) != first_place(other)


def post(session: Session, kind: str, places: list[str], days_ago: int = 0) -> list[Job]:
    """Store what one source lists, one posting per place, each with a good score."""
    source = session.scalars(select(Source).where(Source.kind == kind)).first()
    if source is None:
        source = Source(kind=kind, name=kind, url=f"https://{kind}.example", status="approved")
        session.add(source)
        session.commit()
    jobs = [
        NormalizedJob("Acme", f"{kind}{n}", "Optical Engineer", f"https://e.x/{kind}{n}", place)
        for n, place in enumerate(places)
    ]
    now = utcnow() - timedelta(days=days_ago)
    store_jobs(session, source, jobs, now, partial=kind == "themuse")
    rows = list(session.scalars(select(Job).where(Job.source_id == source.id).order_by(Job.id)))
    for job in rows:
        if session.scalar(select(Assessment.id).where(Assessment.job_id == job.id)) is None:
            session.add(Assessment(job_id=job.id, filter_passed=True, fit_score=80))
    session.commit()
    return rows


@pytest.mark.parametrize(("board", "search"), SAME[:3] + SAME[7:9])
def test_a_job_you_applied_to_does_not_come_back(session: Session, board: str, search: str) -> None:
    (own,) = post(session, "greenhouse", [board])
    post(session, "themuse", [search])
    assert len(gather_today(session).jobs) == 1
    track(session, own.id, "interviewing")
    assert gather_today(session).jobs == [] and build_tasks(session, UTC) == []


def upgraded(session: Session) -> None:
    """Take the database back to the version before, and up again."""
    engine, config = session.get_bind(), _config()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "c331a0de0001")
    migrate(engine)  # type: ignore[arg-type]
    session.expire_all()


def before(job: Job) -> None:
    """Make a posting what the version before saved: a job of its own, with its own key."""
    job.dedupe_key, job.duplicate_of_id = f"old {job.id}", None


def test_the_upgrade_links_what_was_saved_as_two_jobs(session: Session) -> None:
    (own,) = post(session, "greenhouse", ["Waltham, Massachusetts, United States"], 2)
    (copy,) = post(session, "themuse", ["Waltham, MA"], 1)
    key = own.dedupe_key
    for job in (own, copy):
        before(job)
    session.commit()
    upgraded(session)
    assert (own.dedupe_key, copy.dedupe_key) == (key, key)  # the key new postings get
    assert (own.duplicate_of_id, copy.duplicate_of_id) == (None, own.id)


def test_the_upgrade_passes_over_jobs_that_are_all_closed(session: Session) -> None:
    jobs = post(session, "greenhouse", ["Waltham, Massachusetts"], 2)
    for job in jobs:
        before(job)
        job.status = "closed"
    session.commit()
    upgraded(session)
    assert [job.duplicate_of_id for job in jobs] == [None]


def test_the_upgrade_keeps_two_openings_apart(session: Session) -> None:
    """Nothing says which of the two the other site's posting is."""
    jobs = post(session, "greenhouse", ["Boston, MA", "Boston, MA, USA"], 2)
    jobs += post(session, "themuse", ["Boston"], 1)
    for job in jobs:
        before(job)
    session.commit()
    upgraded(session)
    assert len({job.dedupe_key for job in jobs}) == 1
    assert [job.duplicate_of_id for job in jobs] == [None] * 3


def test_the_upgrade_uses_the_rule_of_the_app() -> None:
    """A change of the rule needs a migration of its own: saved keys would no longer match."""
    saved = importlib.import_module(
        "careerhub.core.migrations.versions.c383a0de0001_places_spelled_differently"
    )
    places = [place for pair in SAME + DIFFERENT for place in pair]
    places += [
        "",
        "; Boston",
        "US",
        "Troms\u00f8",
        "Austin, TX or Remote",
        "Georgia",
        "MA, Boston",
        "Hybrid",
        "|",
        " / ",
    ]
    for place in places:
        assert saved._place(place) == first_place(place), place


def test_an_opening_in_another_city_is_no_repost(session: Session) -> None:
    """Both were "hybrid", so the second was hidden as the one you had turned down."""
    (old,) = post(session, "greenhouse", ["Hybrid | Boston, MA"], 5)
    react(session, old.id, "not_interested")
    source = session.get(Source, old.source_id)
    assert source is not None
    item = NormalizedJob(
        "Acme", "new", "Optical Engineer", "https://e.x/n", "Hybrid | New York, NY"
    )
    store_jobs(session, source, [item])
    new = session.scalars(select(Job).where(Job.external_id == "new")).one()
    session.add(Assessment(job_id=new.id, filter_passed=True, fit_score=80))
    session.commit()
    assert [card.job_id for card in gather_today(session).jobs] == [new.id]


def test_the_upgrade_links_a_search_site_that_repeats_itself(session: Session) -> None:
    (own,) = post(session, "greenhouse", ["Waltham, Massachusetts, United States"], 3)
    copies = post(session, "themuse", ["Waltham, MA", "Waltham, MA"], 2)
    for job in (own, *copies):
        before(job)
    session.commit()
    upgraded(session)
    assert [job.duplicate_of_id for job in (own, *copies)] == [None, own.id, own.id]


def test_the_upgrade_follows_a_copy_to_the_job_you_pasted(session: Session) -> None:
    """Pasted text has no place, so the board's posting has another key than the job it joins."""
    text = "Design lenses and test them. " * 20
    pasted = add_job(session, "https://x.example/jobs/9", "Acme", "Optical Engineer", text).job
    (own,) = post(session, "greenhouse", ["Waltham, Massachusetts, United States"], 2)
    (copy,) = post(session, "themuse", ["Waltham, MA"], 1)
    assert own.duplicate_of_id == copy.duplicate_of_id == pasted.id
    own.dedupe_key = "old"
    before(copy)
    session.commit()
    upgraded(session)
    assert own.duplicate_of_id == copy.duplicate_of_id == pasted.id
