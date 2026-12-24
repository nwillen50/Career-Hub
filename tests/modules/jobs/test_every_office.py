"""Every office a posting lists counts, and an unread country never rejects a job (CH-278)."""

from __future__ import annotations

from typing import Any

import pytest

from careerhub.core.models import Company, Job
from careerhub.modules.jobs import ashby, lever
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import apply_filters
from careerhub.modules.jobs.places import MAX_PLACES, join_places, parse_place
from careerhub.modules.jobs.store import NormalizedJob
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
    assert many is not None and many.count(";") == MAX_PLACES - 1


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
