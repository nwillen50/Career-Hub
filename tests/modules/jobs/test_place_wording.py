"""How a posting writes its place or title must not hide a good job (CH-290). Made-up jobs."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from careerhub.core.models import Company, Job
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import FilterResult, apply_filters
from careerhub.profile.models import HardConstraints, Preferences

STARTER = Path(__file__).parents[3] / "docs/examples/preferences.yaml"
MINE = Preferences.model_validate(yaml.safe_load(STARTER.read_text())).hard_constraints


def check(
    listed: str | None, title: str = "Engineer", mine: HardConstraints = MINE, **facts: object
) -> FilterResult:
    """Run the starter rules on a job its board lists at `listed`."""
    job = Job(
        company=Company(name="Acme", name_key="acme"),
        title=title,
        location=listed,
        structured_fields={},
    )
    return apply_filters(job, JobFields.model_validate(facts), mine)


@pytest.mark.parametrize("listed", ["Remote (US)", "Remote", "Remote - US", "Anywhere"])
def test_a_job_listed_as_remote_is_kept_when_the_text_does_not_say(listed: str) -> None:
    result = check(listed, remote="unknown", locations=[listed])
    assert result.passed and "listed as" in result.uncertain[0]
    no_remote = MINE.model_copy(update={"remote_ok": False, "locations": ["Berlin, Germany"]})
    assert not check("Remote (US)", mine=no_remote, locations=["Remote (US)"]).passed


def test_an_office_only_the_board_lists_counts() -> None:
    assert check("San Francisco, CA; New York, NY", locations=["San Francisco, CA"]).passed
    assert not check("San Francisco, CA; Austin, TX", locations=["San Francisco, CA"]).passed


@pytest.mark.parametrize(
    "place", ["United States", "US", "Multiple locations", "Massachusetts, US", "North America"]
)
def test_a_place_that_may_include_mine_is_flagged(place: str) -> None:
    result = check(place, locations=[place])
    assert result.passed and "doesn't say which city" in result.uncertain[0]


@pytest.mark.parametrize(
    "place",
    [
        "California, US",
        "Germany",
        "Europe",
        "Austin, TX",
        "Multiple Locations, India",
        "Bangalore, India (Flexible)",
    ],
)
def test_a_place_that_cannot_be_mine_is_still_removed(place: str) -> None:
    assert not check(place, locations=[place]).passed


def test_a_city_the_model_read_settles_a_vague_listing() -> None:
    assert not check("United States", locations=["Austin, TX"]).passed


@pytest.mark.parametrize(
    ("place", "kept"),
    [
        ("Cambridge, MA", True),
        ("Somerville, MA, USA", True),
        ("Cambridge MA", True),
        ("Cambridge, Mass.", True),
        ("Cambridge, United Kingdom", False),
        ("Somerville, NJ", False),
        ("Waltham, MA", False),  # not next door: the starter file says to list it
    ],
)
def test_boston_covers_the_towns_beside_it(place: str, kept: bool) -> None:
    assert check(place, locations=[place]).passed is kept
    assert check(place).passed is kept


@pytest.mark.parametrize(
    ("title", "kept"),
    [
        ("Member of Technical Staff, New Grad", True),
        ("Members of the Technical Staff", True),
        ("Staff Engineer", False),
        ("Staff Engineer, Technical Staff", False),
        ("Senior Member of Technical Staff", False),
    ],
)
def test_technical_staff_is_a_job_name_not_a_level(title: str, kept: bool) -> None:
    result = check("Boston, MA", title)
    assert result.passed is kept
    if kept:
        assert "job name" in result.uncertain[0]


def test_technical_staff_can_still_be_excluded() -> None:
    mine = MINE.model_copy(update={"excluded_title_words": ["technical staff"]})
    assert not check("Boston, MA", "Member of Technical Staff", mine).passed


@pytest.mark.parametrize("listed", ["Remote, US", "Remote - US", "Remote (United States)"])
def test_with_remote_off_a_remote_job_is_not_maybe_in_boston(listed: str) -> None:
    mine = MINE.model_copy(update={"remote_ok": False})
    assert not check(listed, mine=mine, locations=[listed]).passed


@pytest.mark.parametrize("wanted", ["Boston", "Boston, Massachusetts, USA", "Springfield"])
@pytest.mark.parametrize("place", ["United States", "Massachusetts"])
def test_a_wanted_city_without_its_state_can_be_in_a_vague_place(wanted: str, place: str) -> None:
    mine = MINE.model_copy(update={"locations": [wanted]})
    assert check(place, mine=mine, locations=[place]).passed
