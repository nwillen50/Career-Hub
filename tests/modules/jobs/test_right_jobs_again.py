"""What the second review of CH-343 found. Every name and place is made up."""

from __future__ import annotations

from datetime import date

import pytest

from careerhub.core.models import Company, Job
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import FilterResult, apply_filters
from careerhub.modules.jobs.visa import visa_flag
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints

ME = Eligibility("bachelor", date(2027, 5, 15), "us_citizen", ("US",))


def check(place: str, fields: JobFields, text: str = "Build.", title: str = "SWE") -> FilterResult:
    job = Job(company=Company(name="Acme", name_key="acme"), title=title, location=place,
              raw_text=text, structured_fields={})  # fmt: skip
    return apply_filters(job, fields, HardConstraints(locations=["Boston, MA"]), ME)


@pytest.mark.parametrize(
    "place",
    ["Toronto, ON, CA (Remote)", "Bangalore, Karnataka, IN (Remote)", "Remote, ON, CA",
     "Munich, Bavaria, DE (Remote)", "Remote - CA, Canada"],
)  # fmt: skip
def test_a_place_abroad_with_its_province_keeps_the_visa_note(place: str) -> None:
    assert visa_flag(JobFields(locations=[place], remote="remote"), place, ["US"]) is not None


@pytest.mark.parametrize("place", ["Austin, TX (Remote)", "Denver, CO (Remote)", "London (Remote)"])
def test_an_onsite_job_in_another_city_stays_hidden(place: str) -> None:
    assert not check(place, JobFields(remote="onsite")).passed


def test_a_window_that_really_ends_in_january_still_rules_out() -> None:
    fields = JobFields(graduation_latest=date(2027, 1, 1), remote="onsite")
    text = "You must have graduated by January 1, 2027."
    assert not check("Boston, MA", fields, text).passed


@pytest.mark.parametrize("title", ["Software Engineer (Not Remote)", "Engineer, Non-Remote"])
def test_not_remote_is_not_remote(title: str) -> None:
    assert not check("Austin, TX", JobFields(locations=["Austin, TX"]), title=title).passed


@pytest.mark.parametrize("place", ["Astoria, OR", "Flushing, MI"])
def test_towns_in_other_states_are_not_new_york(place: str) -> None:
    job = Job(title="Engineer", location=place, company=Company(name="Acme", name_key="acme"))
    assert not apply_filters(job, None, HardConstraints(locations=["New York"])).passed
