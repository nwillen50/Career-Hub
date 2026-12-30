"""Titles, places and dates written in common ways don't hide a good job (CH-312). Made-up jobs."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from careerhub.core.models import Company, Job
from careerhub.modules.jobs.extract import JobFields, _deadline_year
from careerhub.modules.jobs.filters import FilterResult, apply_filters
from careerhub.modules.jobs.visa import visa_flag
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints

ME = Eligibility("bachelor", date(2027, 5, 1), "us_citizen", ("US",))
WORDS = ["senior", "staff", "principal", "lead", "intern", "ii", "iii"]


def posting(
    title: str = "Software Engineer", place: str = "New York, NY", text: str | None = None
) -> Job:
    return Job(
        company=Company(name="Acme", name_key="acme"),
        title=title,
        location=place,
        raw_text=text,
        structured_fields={},
        first_seen_at=datetime(2026, 12, 10, 12, tzinfo=UTC),
    )


def titled(title: str) -> FilterResult:
    return apply_filters(posting(title), None, HardConstraints(excluded_title_words=WORDS))


@pytest.mark.parametrize(
    "title",
    [
        "Software Engineer I, II, III",
        "Software Engineer I, II or III",
        "Software Engineer I - III",
        "Software Engineer I through III",
        "Software Engineer I/Software Engineer II",
        "Software Engineer I or Software Engineer II",
        "Software Engineer (Entry/Mid/Senior)",
        "Software Engineer (Entry, Mid, Senior)",
        "Software Engineer - Junior, Mid & Senior",
        "Software Engineer (Junior - Senior)",
        "Software Engineer, New Grad, Intern",
        "Graduate/Intern Software Engineer",
        "Software Engineer (Intern / Full-Time)",
    ],
)
def test_levels_offered_side_by_side_are_noted_not_hidden(title: str) -> None:
    result = titled(title)
    assert result.passed and "beside another level" in " ".join(result.uncertain)


@pytest.mark.parametrize(
    "title",
    [
        "Intern, Associate Product Management",
        "Software Engineering Intern, 1 year",
        "Intern - Full-Time",
        "Intern - Graduate Programs",
        "Undergraduate/Graduate Intern",
        "Senior Software Engineer (I/II)",
        "Software Engineer II, III",
        "Senior, Lead Engineer",
        "Software Engineering Intern - Junior/Senior",
        "Intern, Junior or Senior",
        "Software Engineer, Intern, Junior Year",
        "Senior & Graduate Recruiter",
        "Associate - Senior Manager",
        "Program Lead, Intern & Entry Level",
    ],
)
def test_a_title_that_offers_only_what_you_excluded_stays_hidden(title: str) -> None:
    assert not titled(title).passed


def placed(place: str, wanted: str) -> bool:
    """Check a place both before a model read the posting and after it copied the place."""
    rules = HardConstraints(locations=[wanted])
    read = JobFields(locations=[place], remote="onsite")
    before = apply_filters(posting(place=place), None, rules).passed
    after = apply_filters(posting(place=place), read, rules).passed
    assert before == after
    return after


@pytest.mark.parametrize(
    ("place", "wanted"),
    [
        ("United States - New York", "New York, NY"),
        ("USA - New York", "New York, NY"),
        ("HQ - New York", "New York, NY"),
        ("Office - New York, United States", "New York, NY"),
        ("NY - New York", "New York, NY"),
        ("London, UK and New York, USA", "New York, NY"),
        ("New York/Boston, MA", "New York, NY"),
        ("New York/Boston, MA", "Boston, MA"),
        ("NY", "New York, NY"),
        ("MA", "Boston, MA"),
        ("United States - Boston", "Boston, MA"),
    ],
)
def test_a_place_that_names_my_city_in_another_order_is_read(place: str, wanted: str) -> None:
    assert placed(place, wanted)


@pytest.mark.parametrize(
    ("place", "wanted"),
    [
        ("Rochester, New York, United States", "New York, NY"),
        ("Buffalo - New York", "New York, NY"),
        ("Seattle, Washington, USA", "Washington, DC"),
        ("United States - Austin", "New York, NY"),
        ("Cambridge, UK", "Boston, MA"),
        ("London, ON", "London, UK"),
        ("CA", "New York, NY"),
        ("Austin, TX and Denver, CO", "Boston, MA"),
    ],
)
def test_a_place_elsewhere_stays_hidden(place: str, wanted: str) -> None:
    assert not placed(place, wanted)


def test_the_note_says_what_is_uncertain() -> None:
    rules = HardConstraints(locations=["New York, NY"])
    both = apply_filters(posting(place="London, UK and New York, USA"), None, rules)
    assert both.uncertain == ["London, UK and New York, USA seems to include New York"]
    state = apply_filters(posting(place="NY"), None, rules)
    assert state.uncertain == ["NY doesn't say which city"]


def test_a_city_the_text_names_alone_still_needs_a_visa() -> None:
    for city, listed in (("Berlin", "Berlin, Germany"), ("Dublin office", "Dublin, Ireland")):
        flag = visa_flag(JobFields(locations=[city], visa_sponsorship="no"), listed, ["US"])
        assert flag is not None and flag.posting_refuses


@pytest.mark.parametrize(
    ("listed", "read"),
    [
        ("San Francisco; Toronto, Canada", ["San Francisco", "Toronto, Canada"]),
        ("NYC, London", ["NYC", "London, UK"]),
        ("New York, NY", ["London, UK"]),
    ],
)
def test_a_us_office_needs_no_visa(listed: str, read: list[str]) -> None:
    assert visa_flag(JobFields(locations=read, visa_sponsorship="no"), listed, ["US"]) is None


@pytest.mark.parametrize(
    ("text", "read", "right"),
    [
        (
            "Apply by December 31. As of December 31, 2025, we manage $50 billion.",
            date(2025, 12, 31),
            date(2026, 12, 31),
        ),
        ("Apply by December 31, 2025.", date(2025, 12, 31), date(2025, 12, 31)),
        (
            "Apply by December 31, 2025. Reminder: apply by December 31!",
            date(2025, 12, 31),
            date(2025, 12, 31),
        ),
        ("Apply by December 31.", date(2025, 12, 31), date(2026, 12, 31)),
    ],
)
def test_last_years_date_elsewhere_does_not_pass_the_deadline(
    text: str, read: date, right: date
) -> None:
    job = posting(text=text)
    job.posted_on = date(2026, 12, 10)
    assert _deadline_year(job, read) == right


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        ("Graduating by this June. \u00a9 2025 Acme", False),
        ("Graduating this spring. We raised $40M in 2025.", False),
        ("For students.\nCopyright Acme Inc. 2025, all graduates welcome", False),
        ("You graduate by June 2025.", True),
        ("Graduation date:\nMay to June 2025", True),
        ("Open to the class of 2025", True),
        ("We hire people finishing between Dec 2024 and June 2025", True),
        ("Must be a rising senior (June 2025)", True),
        ("Conferral date no later than June 2025", True),
        ("Graduation window\nDecember 2024 to June 2025", True),
        ("You must be graduating between:\nDecember 2024\nJune 2025", True),
        ("Expected graduation date\nMay 2025", True),
        ("A graduation date between December 2024\nand June 2025", True),
        ("We want recent graduates. The window is December 2024 to June 2025.", True),
        ("BSc in Computer Science, June 2025", True),
        ("Class year: 2025", True),
        ("New graduates welcome\nFounded in 2025.", False),
    ],
)
def test_only_a_year_about_graduating_hides(text: str, hidden: bool) -> None:
    fields = JobFields(graduation_latest=date(2025, 6, 30))
    assert apply_filters(posting(text=text), fields, HardConstraints(), ME).passed is not hidden


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        ("U.S. citizenship is required. We are unable to offer green card sponsorship.", True),
        ("US citizenship required; no visa or green card sponsorship available.", True),
        ("Must be a US citizen; permanent resident status does not qualify.", True),
        ("U.S. citizenship required (green card not accepted).", True),
        ("Must be a U.S. citizen. We do not sponsor work visas or green cards.", True),
        ("US citizenship required. No green cards.", True),
        ("Only US citizens or green cards accepted", False),
        ("We cannot sponsor visas or green cards. US citizens or permanent residents only", False),
        ("US Citizen or LPR", False),
        ("Must be a US citizen or green card holder (no visa sponsorship).", False),
        ("US citizens and green card holders only, no visa sponsorship", False),
        ("US citizen or green card holder required, sponsorship is not available.", False),
        ("Must be a U.S. Citizen or Green Card holder to support government contracts.", False),
        ("Must be a US citizen or permanent resident. No green card or visa sponsorship.", False),
        ("U.S. persons only. No green card or H-1B sponsorship available.", False),
        ("Lawful permanent resident is fine. No permanent residency sponsorship.", False),
        ("US citizens only. No green card or visa sponsorship.", True),
        ("Must be a US citizen or green card holder.", False),
    ],
)
def test_citizens_only_is_told_from_us_persons(text: str, hidden: bool) -> None:
    holder = Eligibility("bachelor", ME.graduation, "work_authorized", ("US",))
    fields = JobFields(work_authorization="us_citizen_required")
    assert apply_filters(posting(text=text), fields, HardConstraints(), holder).passed is not hidden


def test_an_office_beside_remote_counts_when_remote_is_off() -> None:
    rules = HardConstraints(locations=["New York, NY"], remote_ok=False)

    def passes(listed: str) -> bool:
        read = JobFields(locations=listed.split("; "), remote="remote")
        return apply_filters(posting(place=listed), read, rules).passed

    assert passes("New York, NY; Remote")
    assert not passes("Austin, TX; Remote")
    assert not passes("Remote")
    assert not passes("New York, NY")


@pytest.mark.parametrize(
    "text",
    ["BEng or MEng", "B.Tech/M.Tech", "BA/BS or advanced degree", "Bachelor's degree or higher"],
)
def test_more_ways_to_accept_a_bachelors(text: str) -> None:
    fields = JobFields(degree_required="master")
    assert apply_filters(posting(text=text), fields, HardConstraints(), ME).passed


def test_long_odd_text_stays_fast() -> None:
    """Every new pattern reads hostile text without slowing down."""
    title = "I " + "Engineer I, " * 90
    place = "New York - " * 5000
    text = "December 31 " * 9000 + "green card " * 9000
    rules = HardConstraints(excluded_title_words=WORDS, locations=["New York, NY"])
    fields = JobFields(graduation_latest=date(2025, 6, 30), deadline=date(2025, 12, 31))
    job = posting(title, place, text)
    job.posted_on = date(2026, 12, 10)
    assert apply_filters(job, fields, rules, ME) and _deadline_year(job, fields.deadline)
