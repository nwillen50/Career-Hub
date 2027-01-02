"""Which postings are one job, and when one closes: gaps found by breaking the code."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.store import NormalizedJob, dedupe_key, first_listed, store_jobs

START = datetime(2026, 10, 1, 7, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def source(db: Session, kind: str, name: str = "") -> Source:
    row = Source(kind=kind, name=name or kind, url=f"https://{name or kind}", status="approved")
    db.add(row)
    db.commit()
    return row


def posting(
    number: str, title: str = "Analyst", place: str | None = "Boston, MA", url: str = "",
    company: str = "Acme",
) -> NormalizedJob:  # fmt: skip
    return NormalizedJob(company, number, title, url or f"https://example.com/{number}", place, "x")


def job(db: Session, number: str, where: Source) -> Job:
    return db.scalars(select(Job).where(Job.external_id == number, Job.source_id == where.id)).one()


def test_a_job_posted_three_times_was_first_seen_the_first_time(session: Session) -> None:
    board = source(session, "greenhouse")
    for n in range(3):
        store_jobs(session, board, [posting(str(n))], START + n * DAY)
    assert first_listed(session, [job(session, "2", board)]) == {job(session, "2", board).id: START}


def test_a_posting_that_was_still_open_then_is_no_earlier_round(session: Session) -> None:
    """Two openings side by side; one closes later. The other is not a repost of it."""
    board = source(session, "greenhouse")
    store_jobs(session, board, [posting("1"), posting("2")], START)
    store_jobs(session, board, [posting("2")], START + DAY)
    assert job(session, "1", board).status == "closed"
    assert first_listed(session, [job(session, "2", board)]) == {}


@pytest.mark.parametrize(("days", "status"), [(13, "new"), (14, "closed")])
def test_a_search_sites_job_closes_after_two_weeks_unseen(
    session: Session, days: int, status: str
) -> None:
    search = source(session, "themuse")
    store_jobs(session, search, [posting("1")], START, partial=True)
    for day in range(1, days + 1):
        store_jobs(session, search, [], START + day * DAY, partial=True)
        search.last_fetched_at = START + day * DAY
    assert job(session, "1", search).status == status


def test_after_a_break_of_nine_days_the_two_weeks_start_again(session: Session) -> None:
    search = source(session, "themuse")
    store_jobs(session, search, [posting("1")], START, partial=True)
    search.last_fetched_at = START + 6 * DAY
    store_jobs(session, search, [], START + 15 * DAY, partial=True)
    assert job(session, "1", search).status == "new"


def test_a_job_another_followed_board_still_lists_stays_on_the_search_site(
    session: Session,
) -> None:
    search = source(session, "themuse")
    first, second = source(session, "greenhouse"), source(session, "lever")
    store_jobs(session, search, [posting("m")], START, partial=True)
    store_jobs(session, first, [posting("g")], START)
    store_jobs(session, second, [posting("l")], START)
    store_jobs(session, first, [], START + DAY)
    store_jobs(session, search, [], START + DAY, partial=True)
    assert job(session, "m", search).status == "new"
    store_jobs(session, second, [], START + 2 * DAY)
    store_jobs(session, search, [], START + 2 * DAY, partial=True)
    assert job(session, "m", search).status == "closed"


@pytest.mark.parametrize(("openings", "linked"), [(1, True), (2, False)])
def test_a_pasted_job_is_tied_to_the_board_only_when_it_is_clear_which_one(
    session: Session, openings: int, linked: bool
) -> None:
    mine, board = source(session, "manual"), source(session, "greenhouse")
    store_jobs(session, mine, [posting("p", place=None)], START, close_missing=False)
    places = ["Boston, MA", "Denver, CO"][:openings]
    listing = [posting(str(n), place=place) for n, place in enumerate(places)]
    store_jobs(session, board, listing, START + DAY)
    links = {job(session, str(n), board).duplicate_of_id for n in range(openings)}
    assert links == ({job(session, "p", mine).id} if linked else {None})


def test_another_companys_posting_with_the_same_number_leaves_yours_alone(
    session: Session,
) -> None:
    mine, board = source(session, "manual"), source(session, "greenhouse")
    store_jobs(
        session, mine, [posting("77", "Chemist", url="https://beta.example/77", company="Beta")],
        START, close_missing=False,
    )  # fmt: skip
    store_jobs(session, board, [posting("77")], START + DAY)
    added = job(session, "77", mine)
    assert (added.company.name, added.duplicate_of_id) == ("Beta", None)
    assert job(session, "77", board).duplicate_of_id is None


def test_only_the_first_place_tells_whether_two_postings_are_one_job() -> None:
    key = dedupe_key("Acme", "Analyst", "Boston, MA")
    assert dedupe_key("Acme", "Analyst", "Boston, MA; Denver, CO") == key
    assert dedupe_key("Acme", "Analyst", "Denver, CO; Boston, MA") != key
