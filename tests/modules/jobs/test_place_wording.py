"""How a posting writes its place or title must not hide a good job (CH-290). Made-up jobs."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import lever
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import FilterResult, apply_filters, prefilter
from careerhub.modules.jobs.store import NormalizedJob, store_jobs
from careerhub.profile.models import HardConstraints, Preferences

STARTER = Path(__file__).parents[3] / "docs/examples/preferences.yaml"
MINE = Preferences.model_validate(yaml.safe_load(STARTER.read_text())).hard_constraints


@pytest.fixture
def session(tmp_path: Path) -> Session:
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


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


def in_city(wanted: str, place: str, **own: object) -> bool:
    mine = HardConstraints.model_validate({"locations": [wanted], "remote_ok": False, **own})
    return check(place, mine=mine, locations=[place]).passed


@pytest.mark.parametrize(
    ("wanted", "place"),
    [
        ("New York, NY", "Rochester, New York, United States"),
        ("New York, NY", "Albany, New York"),
        ("New York, NY", "Manhattan, KS"),
        ("Washington, DC", "Seattle, Washington, United States"),
        ("Cambridge, MA", "Cambridge, United Kingdom"),
        ("Portland, OR", "Portland, ME"),
        ("Boston", "Boston, United Kingdom"),
    ],
)
def test_a_town_named_like_my_city_or_its_state_is_not_my_city(wanted: str, place: str) -> None:
    assert not in_city(wanted, place)


@pytest.mark.parametrize(
    ("wanted", "place"),
    [
        ("New York, NY", "New York, New York, United States"),
        ("New York, NY", "New York City, NY"),
        ("New York, NY", "Greater New York City Area"),
        ("New York, NY", "NYC (Hybrid)"),
        ("New York, NY", "US - New York"),
        ("New York, NY", "US-NY-New York"),
        ("New York, NY", "Bronx, New York, United States"),
        ("New York, NY", "Brooklyn, NY"),
        ("New York, NY", "Boston, MA or New York, NY"),
        ("NYC", "New York, NY"),
        ("New York", "Albany, New York"),  # the state is what this says too
        ("Massachusetts", "Worcester, MA, USA"),
        ("Washington, DC", "Washington, District of Columbia, United States"),
        ("Washington, DC", "Washington, D.C."),
        ("Boston, Massachusetts, USA", "Boston, MA"),
        ("San Francisco, CA", "South San Francisco, California, United States"),
        ("London, UK", "London, England, United Kingdom"),
        ("Munich, Germany", "Munich, DE"),
    ],
)
def test_other_ways_to_write_my_city_still_count(wanted: str, place: str) -> None:
    assert in_city(wanted, place)


def test_my_own_names_for_a_place_count_whatever_the_state() -> None:
    own = {"Boston, MA": ["Providence, RI", "Nashua"]}
    assert in_city("Boston, MA", "Providence, RI", location_aliases=own)
    assert in_city("Boston, MA", "Nashua, New Hampshire, United States", location_aliases=own)
    assert not in_city("Boston, MA", "Portland, ME", location_aliases=own)


@pytest.mark.parametrize(
    ("place", "ruled_out"),
    [
        ("Austin, Texas, United States", True),
        ("Austin, TX, USA", True),
        ("Austin, TX", True),
        ("United States", False),
        ("Austin, Texas, United States; Remote", False),
        ("Austin, TX (Hybrid)", False),
        ("Munich", False),
        ("Boston, Massachusetts, United States", False),
    ],
)
def test_no_model_reads_a_job_whose_place_already_rules_it_out(
    session: Session, place: str, ruled_out: bool
) -> None:
    """Such readings used up the free daily limit while better jobs waited (CH-295)."""
    source = Source(kind="greenhouse", name="s", url="u", status="approved")
    session.add(source)
    session.commit()
    store_jobs(session, source, [NormalizedJob("Acme", "1", "Engineer", "u", place, "Text")])
    job = session.scalars(select(Job)).one()
    assert (prefilter(session, job, MINE) is not None) is ruled_out


@pytest.mark.parametrize("mode", ["remote", "hybrid", "onsite", "on-site"])
def test_levers_work_mode_reaches_the_model(mode: str) -> None:
    posting = {"id": "1", "text": "Engineer", "hostedUrl": "https://jobs.lever.co/a/1"}
    job = lever.normalize({**posting, "workplaceType": mode, "descriptionPlain": "Build."}, "Acme")
    assert job.raw_text == f"Build.\nWorkplace: {mode.replace('-', '')}"
    unsaid = lever.normalize({**posting, "workplaceType": "unspecified"}, "Acme")
    assert unsaid.raw_text is None


@pytest.mark.parametrize(
    ("wanted", "place"),
    [
        ("New York, NY", "HQ - New York, NY"),
        ("New York, NY", "3 Times Square, New York, NY 10036, United States"),
        ("New York, NY", "San Francisco, CA, New York, NY"),
        ("New York, NY", "Boston, MA and New York, New York"),
        ("Boston, MA", "Kendall Square, Cambridge, MA"),
        ("San Francisco, CA", "SoMa, San Francisco, CA"),
        ("London, UK", "Shoreditch, London, UK"),
        ("London, UK", "1 High St, Shoreditch, London, United Kingdom"),
        ("Toronto, ON", "Toronto, Ontario, Canada"),
        ("Montreal, QC", "Montréal, Québec, Canada"),
        ("Vancouver, BC", "Vancouver, British Columbia, Canada"),
        ("Washington, DC", "Washington, D.C., United States"),
        ("San Francisco, CA", "San Francisco, Calif., United States"),
        ("Boston, MA", "Boston, Suffolk County, United States"),
        ("Munich, Bavaria, Germany", "Munich, Bayern, Germany"),
    ],
)
def test_my_city_counts_wherever_and_however_it_is_written(wanted: str, place: str) -> None:
    assert in_city(wanted, place)  # CH-302


@pytest.mark.parametrize(
    ("wanted", "place"),
    [
        ("New York, NY", "Rochester, New York, United States"),
        ("New York, NY", "Downtown, Rochester, NY"),
        ("New York, NY", "Manhattan, KS"),
        ("Boston, MA", "Back Bay, Boston, Lincolnshire, United Kingdom"),
        ("Washington, DC", "Seattle, Washington, United States"),
        ("London, UK", "Downtown, London, Ontario, Canada"),
        ("Toronto, ON", "Toronto, OH, United States"),
        ("Paris, France", "Lamar County, Paris, TX"),
    ],
)
def test_a_place_that_only_sounds_like_my_city_does_not_count(wanted: str, place: str) -> None:
    assert not in_city(wanted, place)


@pytest.mark.parametrize("place", ["MA, US", "MA, United States"])
def test_a_state_alone_may_include_my_city(place: str) -> None:
    mine = HardConstraints(locations=["Boston, MA"], remote_ok=False)
    result = check(place, mine=mine)
    assert result.passed and "doesn't say which city" in result.uncertain[0]
    assert not check("TX, US", mine=mine).passed


def hidden(session: Session, wanted: str, place: str) -> bool:
    """Say whether a job listed at `place` is ruled out before a model reads it."""
    row = Source(kind="greenhouse", name="Acme", url="g/a", status="approved", config={})
    session.add(row)
    session.commit()
    item = NormalizedJob("Acme", "1", "Engineer", "https://x.example/1", place, "Build.")
    store_jobs(session, row, [item])
    job = session.scalars(select(Job)).one()
    return prefilter(session, job, HardConstraints(locations=[wanted])) is not None


@pytest.mark.parametrize(
    ("wanted", "places"),
    [
        ("Boston, MA", ["Boston, New York, NY", "San Francisco, New York, Boston, USA",
                        "Austin, TX, Boston, United States", "Chicago, Boston, Austin, TX"]),
        ("San Francisco, CA", ["San Francisco, New York, USA", "San Francisco, New York"]),
        ("New York, NY", ["San Francisco, New York", "Boston, New York, USA", "London, New York",
                          "San Francisco, CA, New York, United States"]),
        ("New York, NY", ["New York, London, UK", "New York, Toronto, Canada"]),
        ("London, UK", ["London, New York", "London, Paris, France"]),
        ("Chicago, IL", ["Chicago, Washington, DC"]),
        # Lists with a city that isn't on Career Hub's own list.
        ("Boston, MA", ["Boston, Charlotte, NC", "New York, Boston, Stamford, CT"]),
        ("Seattle, WA", ["Seattle, Portland, OR"]),
        # A whole state with its country, and New York with its country.
        ("California, USA", ["San Francisco, CA", "San Francisco, United States"]),
        ("California, US", ["San Francisco, CA"]),
        ("Georgia, US", ["Atlanta, GA"]),
        ("Texas, United States", ["Austin, Texas, United States"]),
        ("Ontario, Canada", ["Toronto, Ontario, Canada", "Toronto, Canada"]),
        ("New York, USA", ["SoHo, New York, NY"]),
        # Other names of the same city, and a country's code that is also a state's.
        ("San Francisco Bay Area, CA", ["San Francisco, CA"]),
        ("Greater Boston Area, MA", ["Boston, MA"]),
        ("Bangalore, India", ["Bengaluru, Karnataka, India"]),
        ("Munich, Germany", ["München, Deutschland", "Munich, DE"]),
        ("Pune, India", ["Pune, IN"]),
        # No city, or one that a model has to look up.
        ("Boston, MA", ["Headquarters, United States", "East Coast, USA",
                        "New England, United States"]),
        ("San Francisco, CA", ["Northern California, USA"]),
        ("London, UK", ["England, United Kingdom"]),
        ("New York, NY", ["SoHo, New York", "HQ, New York", "Midtown, New York, United States"]),
    ],
)  # fmt: skip
def test_a_job_that_may_be_in_my_city_is_read_first(
    tmp_path: Path, wanted: str, places: list[str]
) -> None:
    for number, place in enumerate(places):  # CH-304
        engine = open_engine(tmp_path / f"{number}.db", new_database_key())
        migrate(engine)
        assert not hidden(session_factory(engine)(), wanted, place), place


@pytest.mark.parametrize(
    ("wanted", "place"),
    [
        ("New York, NY", "Rochester, New York, United States"),
        ("New York, NY", "Buffalo, New York"),
        ("New York, USA", "Rochester, NY"),
        ("Washington, DC", "Vancouver, Washington"),
        ("Los Angeles, CA", "New Orleans, LA, USA"),
        ("Boston, MA", "London, Boston, United Kingdom"),
        ("Boston, MA", "Boston, KY"),
        ("Boston, MA", "HQ, Austin, TX"),
        ("Boston, MA", "Headquarters, Germany"),
        ("Boston, MA", "Austin, USA"),
        ("Texas, USA", "Boston, MA"),
        ("Portland, OR", "Portland, Maine, USA"),
        ("San Francisco Bay Area, CA", "Los Angeles, CA"),
        ("Bangalore, India", "Mumbai, India"),
        ("Boston, MA", "Texas, USA"),
        ("Cambridge, MA", "Cambridge, London, UK"),
        ("Vancouver, WA", "Vancouver, Toronto, Canada"),
    ],
)
def test_a_place_that_is_surely_elsewhere_is_not_read(
    session: Session, wanted: str, place: str
) -> None:
    assert hidden(session, wanted, place)


@pytest.mark.parametrize(
    ("wanted", "place"), [("US", "Boston, MA"), ("U.S.", "Austin, TX"), ("UK", "London, UK")]
)
def test_a_country_can_be_wanted_by_its_letters(wanted: str, place: str) -> None:
    assert in_city(wanted, place)
