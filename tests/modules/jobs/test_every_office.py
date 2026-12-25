"""Every office a posting lists counts, and an unread country never rejects a job (CH-278)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import ashby, lever
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import apply_filters
from careerhub.modules.jobs.places import MAX_PLACES, join_places, parse_place
from careerhub.modules.jobs.reactions import handled_job_ids, react
from careerhub.modules.jobs.store import (
    NormalizedJob,
    first_listed,
    only_visible_copies,
    store_jobs,
)
from careerhub.profile.models import HardConstraints

SF, NYC = "San Francisco, CA", "New York, NY"


def from_lever(**extra: Any) -> NormalizedJob:
    record = {"id": "1", "text": "Engineer", "hostedUrl": "https://jobs.lever.co/a/1", **extra}
    return lever.normalize(record, "Acme")


def from_ashby(**extra: Any) -> NormalizedJob:
    record = {"id": "1", "title": "Engineer", "jobUrl": "https://jobs.ashbyhq.com/a/1", **extra}
    return ashby.normalize(record, "Acme")


@pytest.mark.parametrize(
    ("job", "location"),
    [
        (from_lever(categories={"location": SF}), SF),
        (from_lever(categories={"location": SF, "allLocations": [SF, NYC]}), f"{SF}; {NYC}"),
        (from_lever(categories={"location": SF}, workplaceType="remote"), f"{SF}; Remote"),
        (from_lever(categories={"location": SF}, workplaceType="hybrid"), SF),
        (from_lever(categories={"location": 5, "allLocations": "x"}), None),
        (from_lever(categories=None), None),
        (from_ashby(location=SF, secondaryLocations=[{"location": NYC}]), f"{SF}; {NYC}"),
        (from_ashby(location=SF, isRemote=True), f"{SF}; Remote"),
        (from_ashby(location=SF, isRemote=True, workplaceType="Hybrid"), SF),
        (from_ashby(location="Remote (US)", workplaceType="Remote"), "Remote (US)"),
        (from_ashby(location=SF, secondaryLocations=[None, {"location": 3}, "x"]), SF),
        (from_ashby(secondaryLocations="x"), None),
    ],
)
def test_the_location_names_every_office_and_remote(
    job: NormalizedJob, location: str | None
) -> None:
    assert job.location == location


def test_ashbys_hybrid_jobs_are_not_called_remote() -> None:
    """Ashby sets isRemote on many hybrid jobs, so the clearer field is asked first."""
    hybrid = from_ashby(location=SF, isRemote=True, workplaceType="Hybrid")
    assert hybrid.raw_text == "Workplace: hybrid"
    assert from_ashby(workplaceType="OnSite", isRemote=False).raw_text == "Workplace: onsite"
    assert from_ashby(isRemote=True).raw_text == "Workplace: remote"


def test_joined_places_are_tidy() -> None:
    assert join_places([" Boston, MA ", "boston, ma", "", None]) == "Boston, MA"
    assert join_places([]) is None and join_places([], remote=True) == "Remote"
    many = join_places([f"City {n}" for n in range(99)])
    assert many is not None and many.count(";") == MAX_PLACES - 2
    for places, remote in (([f"City {n}" for n in range(99)], True), ([*"abcdefghij" * 3], True)):
        assert (join_places(places, remote) or "").endswith("; Remote")
    assert (join_places([*(f"City {n}" for n in range(70)), "Remote (US)"]) or "").endswith(
        "; Remote"
    )


def job_in(place: str) -> Job:
    company = Company(name="Acme", name_key="acme")
    return Job(title="Engineer", location=place, company=company, structured_fields={})


def test_a_job_is_not_ruled_out_for_its_first_office() -> None:
    wants = HardConstraints(locations=[NYC], remote_ok=True)
    assert apply_filters(job_in(f"{SF}; {NYC}"), None, wants).passed
    assert not apply_filters(job_in(SF), None, wants).passed


@pytest.mark.parametrize(
    ("place", "city", "region"),
    [
        ("Boston, MA (Hybrid)", "Boston", "MA"),
        ("Boston, MA - Hybrid", "Boston", "MA"),
        ("Hybrid - Boston, MA", "Boston", "MA"),
        ("Boston, MA (On-site)", "Boston", "MA"),
        ("New York, NY 10001", "New York", "NY"),
        ("New York, NY 10001-1234", "New York", "NY"),
    ],
)
def test_the_way_of_working_and_zip_code_are_not_part_of_a_place(
    place: str, city: str, region: str
) -> None:
    read = parse_place(place)
    assert (read.city, read.region, read.country, read.text) == (city, region, "US", place)


@pytest.mark.parametrize("place", ["San Francisco", "Boston, MA (Hybrid)", "New York, NY 10001"])
def test_an_unread_country_is_not_the_wrong_country(place: str) -> None:
    wants = HardConstraints(locations=["United States"])
    result = apply_filters(job_in(place), JobFields(locations=[place]), wants)
    assert result.passed
    assert bool(result.uncertain and "couldn't be read" in result.uncertain[0]) == (
        place == "San Francisco"
    )
    abroad = apply_filters(job_in("Berlin, Germany"), None, wants)
    assert not abroad.passed  # a country that was read is still compared
    wants_city = HardConstraints(locations=["Boston, MA"])
    assert not apply_filters(job_in("San Francisco"), None, wants_city).passed


@pytest.mark.parametrize(
    "place", ["Europe", "EMEA", "LATAM", "APAC", "London", "Toronto", "Zürich"]
)
def test_a_place_known_to_be_elsewhere_is_not_unread(place: str) -> None:
    wants = HardConstraints(locations=["United States"])
    assert not apply_filters(job_in(place), JobFields(locations=[place]), wants).passed


@pytest.mark.parametrize("place", ["North America", "Americas", "Worldwide", "Springfield"])
def test_a_region_that_holds_the_wanted_country_is_shown_with_a_flag(place: str) -> None:
    result = apply_filters(job_in(place), None, HardConstraints(locations=["United States"]))
    assert result.passed and "couldn't be read" in result.uncertain[0]


T0 = datetime(2026, 12, 1, 7, tzinfo=UTC)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def board(session: Session, kind: str) -> Source:
    source = Source(kind=kind, name="Acme", url=kind, status="approved", config={"board": "a"})
    session.add(source)
    session.commit()
    return source


def offices(number: str, *places: str, **extra: Any) -> NormalizedJob:
    categories = {"location": places[0], "allLocations": list(places)}
    job = from_lever(id=number, categories=categories, **extra)
    return replace(job, url=f"https://jobs.lever.co/a/{number}")


@pytest.mark.parametrize("before", [(SF,), (SF, NYC)])
def test_a_repost_with_other_offices_is_still_the_job_you_turned_down(
    session: Session, before: tuple[str, ...]
) -> None:
    source = board(session, "lever")
    store_jobs(session, source, [offices("1", *before)], T0)
    react(session, session.scalars(select(Job.id)).one(), "not_interested")
    again = offices("2", SF, "Austin, TX", workplaceType="remote")
    store_jobs(session, source, [again], T0 + timedelta(days=9))
    new = session.scalars(select(Job).where(Job.external_id == "2")).one()
    assert new.id in handled_job_ids(session)
    assert first_listed(session, [new]) == {new.id: T0}


@pytest.mark.parametrize("extra", [{"workplaceType": "remote"}, {}])
def test_a_search_site_that_names_one_office_has_the_same_job(
    session: Session, extra: dict[str, str]
) -> None:
    found = NormalizedJob("Acme", "m1", "Engineer", "https://m.x/1", SF)
    store_jobs(session, board(session, "themuse"), [found], partial=True)
    store_jobs(session, board(session, "lever"), [offices("1", SF, NYC, **extra)])
    assert len(session.scalars(only_visible_copies(select(Job))).all()) == 1


def test_a_us_city_without_its_state_is_not_maybe_in_another_country() -> None:
    company = Company(name="Acme", name_key="acme")
    for city, wanted, passed in (
        ("San Francisco", "United Kingdom", False),
        ("San Francisco", "United States", True),
        ("Springfield", "United Kingdom", True),  # not known, so not rejected
    ):
        job = Job(company=company, title="Engineer", location=city, structured_fields={})
        assert apply_filters(job, None, HardConstraints(locations=[wanted])).passed is passed


def test_the_twentieth_office_counts() -> None:
    offices = [f"City{n}, TX" for n in range(19)] + ["Boston, MA"]
    place = from_lever(categories={"location": offices[0], "allLocations": offices}).location
    job = Job(
        company=Company(name="Acme", name_key="acme"),
        title="Engineer",
        location=place,
        structured_fields={},
    )
    assert apply_filters(job, None, HardConstraints(locations=["Boston, MA"])).passed
