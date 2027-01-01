"""Rounds, wishes, pay and classes as postings write them (CH-366). Everything here is made up."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from careerhub.core.models import Company, Job
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import FilterResult, apply_filters
from careerhub.modules.jobs.greenhouse import html_to_text
from careerhub.modules.jobs.rounds import open_round
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints

TODAY = date(2027, 1, 4)
OCTOBER = date(2026, 10, 15)
MAY = Eligibility("bachelor", date(2027, 5, 15), "us_citizen", ("US",))
DECEMBER = Eligibility("bachelor", date(2026, 12, 18), "us_citizen", ("US",))
RULES = HardConstraints(locations=["Boston, MA"], min_salary_usd=60_000)


def check(text: str, me: Eligibility = MAY, title: str = "Analyst", **read: Any) -> FilterResult:
    job = Job(company=Company(name="Acme", name_key="acme"), title=title,
              location="Boston, MA", raw_text=text, structured_fields={})  # fmt: skip
    return apply_filters(
        job, JobFields(locations=["Boston, MA"], remote="onsite", **read), RULES, me
    )


def test_the_last_round_does_not_come_back_next_year() -> None:
    text = "Round 1: October 15; Round 2: January 20"
    second = open_round(text, OCTOBER, TODAY)
    assert second == date(2027, 1, 20)
    assert open_round(text, second, date(2027, 1, 21)) == second


@pytest.mark.parametrize(
    "more",
    [
        "You must graduate no later than June 30, 2027.",
        "You must be able to start no later than August 2, 2027.",
        "The program runs from June 7 until August 20, 2027.",
        "Final round interviews: January 22, 2027.",
        "Final-round interviews: November 12, 2026.",
        "Last updated: November 2, 2026.",
    ],
)
def test_another_date_is_not_the_deadline(more: str) -> None:
    text = f"Priority deadline: October 15, 2026, then rolling. {more}"
    assert open_round(text, OCTOBER, TODAY) is None


@pytest.mark.parametrize(
    "text",
    [
        "For priority consideration, apply by October 15, 2026. Applications are then rolling.",
        "To receive priority consideration, please submit your application by October 15, 2026.",
        "Priority consideration deadline: October 15, 2026. Open until filled.",
    ],
)
def test_priority_consideration(text: str) -> None:
    assert open_round(text, OCTOBER, TODAY) is None


def test_first_round_applications_due() -> None:
    text = (
        "First round applications due October 15, 2026. "
        "Second round applications due January 20, 2027."
    )
    assert open_round(text, OCTOBER, TODAY) == date(2027, 1, 20)


DATES_FIRST = html_to_text(
    "<ul><li>October 15, 2026: Priority deadline</li><li>January 20, 2027: Final deadline</li></ul>"
)


def test_the_date_before_its_words_the_end() -> None:
    last = date(2027, 1, 20)
    assert open_round(DATES_FIRST, last, date(2027, 2, 1)) == last


def test_the_date_before_its_words_the_first() -> None:
    assert open_round(DATES_FIRST, OCTOBER, TODAY) == date(2027, 1, 20)


@pytest.mark.parametrize(
    "body",
    [
        "<h3>Required qualifications, capabilities, and skills</h3><ul><li>Bachelor's degree</li>"
        "</ul><h3>Preferred qualifications, capabilities, and skills</h3>"
        "<ul><li>Master's degree in statistics</li></ul>",
        "<p>Requirements:</p><ul><li>Bachelor's degree</li></ul><p>Preferred Requirements:</p>"
        "<ul><li>Master's degree in statistics</li></ul>",
        "<p>Bachelor's degree</p><p>Nice to have (not required):</p>"
        "<ul><li>Master's degree</li></ul>",
    ],
)
def test_preferred_headings(body: str) -> None:
    assert check(html_to_text(body), degree_required="master").passed


@pytest.mark.parametrize(
    "text",
    [
        "Bachelor's degree required. Master's or PhD preferred.",
        "Bachelor's degree in statistics.\nMS/PhD preferred.",
        "Bachelor's degree in statistics.\nAdvanced degree (MS or PhD) preferred.",
        "Bachelor's degree in statistics.\nA Master's degree would be a plus.",
    ],
)
def test_preferred_in_the_sentence(text: str) -> None:
    assert check(text, degree_required="master").passed


@pytest.mark.parametrize(
    "text",
    [
        "Preferred skills\nPython\nEducation and Experience\nMaster's degree in statistics",
        "Preferred qualifications\nPython\nEducation & Experience\nMaster's degree in statistics",
        "Preferred qualifications\nPython\nAcademic background\nMaster's degree in statistics",
        "MS in CS (PhD preferred) with research experience",
    ],
)
def test_a_required_degree_is_still_dropped(text: str) -> None:
    assert not check(text, degree_required="master").passed


@pytest.mark.parametrize(
    "text",
    [
        "Colorado: $52,000 - $58,000\nBoston: $72,000 - $85,000 plus bonus",
        "Colorado: $52,000 - $58,000\nBoston: between $72,000 and $85,000",
        "Colorado: $52,000/yr - $58,000/yr\nBoston: $72,000/yr - $85,000/yr",
        "Colorado: $52,000 USD - $58,000 USD\nBoston: $72,000 USD - $85,000 USD",
    ],
)
def test_pay_by_state_as_postings_write_it(text: str) -> None:
    assert check(text, salary_min_usd=52_000, salary_max_usd=58_000).passed


@pytest.mark.parametrize(
    ("title", "text", "latest"),
    [
        ("Engineer, New Grad 2027", "You must be graduating in Spring 2027.", date(2027, 5, 31)),
        ("2027 Graduate Analyst", "You finish your degree in Spring 2027.", date(2027, 6, 30)),
        ("2027 Graduate Analyst", "You finish your degree Jan-June 2027.", date(2027, 6, 30)),
    ],
)
def test_a_class_title_and_a_narrower_window(title: str, text: str, latest: date) -> None:
    read = {"graduation_earliest": date(2027, 1, 1), "graduation_latest": latest}
    assert not check(text, DECEMBER, title, **read).passed


def test_a_month_without_a_year_before_a_fall_start() -> None:
    text = "You will have graduated by September."
    read = {"graduation_latest": date(2026, 9, 30)}
    assert not check(text, DECEMBER, "Fall 2026 New Grad Analyst", **read).passed


def test_a_date_in_figures_at_the_end_of_a_sentence() -> None:
    assert open_round("Priority deadline: 10/15/2026. Open until filled.", OCTOBER, TODAY) is None
    text = "Priority deadline: October 15, 2026. Final deadline: 1/20/2027."
    assert open_round(text, OCTOBER, TODAY) == date(2027, 1, 20)


@pytest.mark.parametrize(
    ("text", "then"),
    [
        ("Priority deadline\nOctober 15, 2026\nFinal deadline\nJanuary 20, 2027",
         date(2027, 1, 20)),
        ("Priority deadline: October 15, 2026. Summer program applications close January 20, 2027.",
         date(2027, 1, 20)),
        ("Round 1: October 15, 2026. Round 1 interviews: November 3, 2026.", None),
        ("Applications open September 1, 2026 and close October 15, 2026.", OCTOBER),
    ],
)  # fmt: skip
def test_more_layouts(text: str, then: date | None) -> None:
    assert open_round(text, OCTOBER, TODAY) == then


def test_a_class_that_names_the_winter_before_is_for_december_too() -> None:
    read = {"graduation_earliest": date(2027, 1, 1), "graduation_latest": date(2027, 6, 30)}
    text = "For the class of 2027: graduating in December 2026 or Spring 2027."
    assert check(text, DECEMBER, **read).passed


@pytest.mark.parametrize(
    "wish",
    [
        "Master's degree in statistics (or related field) preferred.",
        "Master's degree in statistics with research experience preferred.",
        "Master's in statistics or an MBA preferred.",
    ],
)
def test_a_preferred_degree_that_was_shown_before(wish: str) -> None:
    assert check(f"Bachelor's degree required. {wish}", MAY, degree_required="master").passed


@pytest.mark.parametrize(
    ("text", "latest"),
    [
        ("You must graduate before your start date.", date(2026, 9, 1)),
        (
            "Your degree must be conferred before your start date in September.",
            date(2026, 9, 30),
        ),
        ("You must have completed your degree no later than September.", date(2026, 9, 30)),
    ],
)
def test_fall_in_the_title_is_when_the_job_starts(text: str, latest: date) -> None:
    title = "Software Engineer, New Grad (Fall 2026)"
    assert not check(text, DECEMBER, title, graduation_latest=latest).passed


@pytest.mark.parametrize(
    "end",
    [
        "Applications close at 11:59 p.m. ET on November 20, 2026.",
        "Final deadline for the 2027 Graduate Program: November 20, 2026.",
        "This position will remain open until November 20, 2026.",
        "\nFinal deadline\nNovember 20, 2026 at 5 PM",
    ],
)
def test_the_last_day_has_passed(end: str) -> None:
    text = f"Priority deadline: October 15, 2026. {end}"
    found = open_round(text, date(2026, 10, 15), date(2027, 1, 4))
    assert found is not None and found < date(2027, 1, 4)


def test_a_fall_term_that_reaches_december_says_so() -> None:
    read = {"graduation_earliest": date(2026, 9, 1), "graduation_latest": date(2026, 11, 30)}
    result = check("Open to Fall 2026 graduates.", DECEMBER, **read)
    assert result.passed and any("check that December counts" in note for note in result.uncertain)
