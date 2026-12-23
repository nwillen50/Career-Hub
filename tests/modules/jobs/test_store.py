from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from careerhub.core.companies import merge_companies
from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import NormalizedJob, dedupe_key, store_jobs
from careerhub.modules.jobs.store import first_listed
from careerhub.web.shortlist import build_entries

T0 = datetime(2026, 10, 1, tzinfo=UTC)


@pytest.fixture
def session(tmp_path: Path) -> Session:
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def make_source(session: Session, url: str = "https://example.com/a") -> Source:
    source = Source(kind="greenhouse", name=url, url=url, status="approved")
    session.add(source)
    session.commit()
    return source


def posting(
    external_id: str = "1", title: str = "Software Engineer", **kw: object
) -> NormalizedJob:
    return NormalizedJob(
        company_name=str(kw.get("company", "Acme")),
        external_id=external_id,
        title=title,
        url=f"https://example.com/jobs/{external_id}",
        location="Boston, MA",
        raw_text="About the job",
        raw_payload={"id": external_id},
    )


def test_new_postings_are_saved_with_their_company_and_raw_data(session: Session) -> None:
    source = make_source(session)
    report = store_jobs(session, source, [posting("1"), posting("2")], T0)
    assert report.new == 2
    job = session.scalars(select(Job).where(Job.external_id == "1")).one()
    assert job.company.name == "Acme" and job.status == "new"
    assert job.raw_payload == {"id": "1"} and job.first_seen_at == T0


def test_a_rerun_adds_no_duplicates_and_refreshes_last_seen(session: Session) -> None:
    source = make_source(session)
    store_jobs(session, source, [posting("1")], T0)
    later = T0 + timedelta(days=1)
    report = store_jobs(session, source, [posting("1", title="Software Engineer II")], later)
    assert (report.new, report.seen_again) == (0, 1)
    job = session.scalars(select(Job)).one()
    assert job.title == "Software Engineer II"
    assert (job.first_seen_at, job.last_seen_at) == (T0, later)
    assert len(session.scalars(select(Company)).all()) == 1


def test_postings_missing_from_a_full_fetch_are_closed_not_deleted(session: Session) -> None:
    source = make_source(session)
    store_jobs(session, source, [posting("1"), posting("2")], T0)
    report = store_jobs(session, source, [posting("1")], T0 + timedelta(days=1))
    assert report.closed == 1
    statuses = {j.external_id: j.status for j in session.scalars(select(Job))}
    assert statuses == {"1": "new", "2": "closed"}


def test_a_returning_posting_is_reopened(session: Session) -> None:
    source = make_source(session)
    store_jobs(session, source, [posting("1")], T0)
    store_jobs(session, source, [], T0 + timedelta(days=1))
    report = store_jobs(session, source, [posting("1")], T0 + timedelta(days=2))
    assert report.reopened == 1 and session.scalars(select(Job)).one().status == "new"


def test_the_same_job_from_another_source_is_linked_to_the_first(session: Session) -> None:
    first, second = make_source(session), make_source(session, "https://example.com/b")
    store_jobs(session, first, [posting("1")], T0)
    report = store_jobs(
        session, second, [posting("99", company="ACME ", title="software  engineer")], T0
    )
    assert report.duplicates == 1
    original = session.scalars(select(Job).where(Job.source_id == first.id)).one()
    copy = session.scalars(select(Job).where(Job.source_id == second.id)).one()
    assert copy.duplicate_of_id == original.id and original.duplicate_of_id is None


def test_different_titles_are_not_duplicates(session: Session) -> None:
    first, second = make_source(session), make_source(session, "https://example.com/b")
    store_jobs(session, first, [posting("1")], T0)
    assert store_jobs(session, second, [posting("2", title="Data Analyst")], T0).duplicates == 0


def test_the_same_posting_twice_at_one_source_is_refused_by_the_database(session: Session) -> None:
    source = make_source(session)
    store_jobs(session, source, [posting("1")], T0)
    session.add(
        Job(
            company_id=1,
            source_id=source.id,
            external_id="1",
            title="x",
            url="u",
            first_seen_at=T0,
            last_seen_at=T0,
            dedupe_key="k",
        )
    )
    with pytest.raises(IntegrityError):
        session.commit()


def test_dedupe_key_ignores_case_spacing_and_punctuation() -> None:
    assert dedupe_key("Acme, Inc.", "Software  Engineer", "Boston, MA") == dedupe_key(
        "acme inc", "software engineer", "boston ma"
    )


def _listing(*rows: tuple[str, str, str]) -> list[NormalizedJob]:
    return [
        NormalizedJob("Acme", i, title, f"https://e.example/{i}", place) for i, title, place in rows
    ]


def test_a_repost_is_recognized_only_after_the_first_posting_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CH-244: a job reposted under a new id looked brand new."""
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "r.db", new_database_key())
    migrate(engine)
    october, november, december = (datetime(2026, m, 5, 3, tzinfo=UTC) for m in (10, 11, 12))
    with session_factory(engine)() as session:
        source = Source(kind="greenhouse", name="Acme", url="u", status="approved")
        other = Source(kind="themuse", name="Muse", url="m", status="approved")
        session.add_all([source, other])
        session.commit()
        store_jobs(session, source, _listing(("1", "Engineer", "Boston")), now=october)
        store_jobs(session, source, [], now=november)  # it closed
        again = ("2", "Engineer", "Boston")
        twins = (("3", "Analyst", "Boston"), ("4", "Analyst", "Boston"))
        store_jobs(
            session, source, _listing(again, ("5", "Engineer", "Austin"), *twins), now=december
        )
        store_jobs(session, other, _listing(("9", "Engineer", "Boston")), now=december)
        rows = {job.external_id: job for job in session.scalars(select(Job))}
        assert first_listed(session, list(rows.values())) == {rows["2"].id: october}
        assert first_listed(session, []) == {}
        notes = {
            e.job_id: e.footnotes
            for e in build_entries(session, [(rows["2"], None), (rows["5"], None)], december)
        }
        # 3 a.m. UTC on Oct 5 is still Oct 4 in New York.
        assert "Reposted: the same job was first seen on Oct 4, 2026" in notes[rows["2"].id]
        assert not any("Reposted" in note for note in notes[rows["5"].id])


def test_openings_listed_together_and_retitled_postings_are_not_mistaken_for_reposts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "r.db", new_database_key())
    migrate(engine)
    nights = [datetime(2026, 12, day, 7, tzinfo=UTC) for day in range(1, 6)]
    twin = ("Engineer", "Boston")
    listings = [
        [("1", *twin), ("3", "Analyst", "Austin")],
        [("1", *twin), ("2", *twin), ("3", "Sales Lead", "Austin")],  # 3 was retitled
        [("2", *twin)],
        [("2", *twin), ("4", "Sales Lead", "Austin"), ("5", "Analyst", "Austin")],
    ]
    with session_factory(engine)() as session:
        source = Source(kind="greenhouse", name="Acme", url="u", status="approved")
        session.add(source)
        session.commit()
        for night, rows in zip(nights, listings, strict=False):
            store_jobs(session, source, _listing(*rows), now=night)
        jobs = {job.external_id: job for job in session.scalars(select(Job))}
        found = first_listed(session, list(jobs.values()))
        assert found == {jobs["4"].id: nights[0]}


def test_a_merged_company_still_matches_after_the_next_listing(session: Session) -> None:
    """The nightly run put the source's own company name back into the key a merge had changed."""
    first, second = make_source(session), make_source(session, "https://example.com/b")
    store_jobs(session, first, [posting(company="Acme Robotics")], T0)
    acme = Company(name="Acme", name_key="acme")
    session.add(acme)
    session.commit()
    merge_companies(session, acme, session.query(Company).filter_by(name="Acme Robotics").one())
    session.commit()
    store_jobs(session, first, [posting(company="Acme Robotics")], T0 + timedelta(days=1))
    assert store_jobs(session, second, [posting()], T0 + timedelta(days=1)).duplicates == 1


@pytest.mark.parametrize("retitled", ["the copy", "the original"])
def test_a_retitled_posting_is_no_longer_a_copy(session: Session, retitled: str) -> None:
    """It stayed hidden behind a job it no longer matched."""
    first, second = make_source(session), make_source(session, "https://example.com/b")
    store_jobs(session, first, [posting()], T0)
    store_jobs(session, second, [posting()], T0)
    changed, other = (second, first) if retitled == "the copy" else (first, second)
    store_jobs(session, changed, [posting(title="Chemist")], T0 + timedelta(days=1))
    assert [job.duplicate_of_id for job in session.scalars(select(Job))] == [None, None]
    # The other source follows, so the two are one job again, and only one of them is a copy.
    store_jobs(session, other, [posting(title="Chemist")], T0 + timedelta(days=2))
    links = [job.duplicate_of_id for job in session.scalars(select(Job))]
    assert sum(link is None for link in links) == 1
