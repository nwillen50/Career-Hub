"""Faults an independent review found in the filter changes of CH-371 (CH-372)."""

from datetime import date

import pytest

from careerhub.core.models import Company, Job
from careerhub.modules.jobs.believable import pays_other_money
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import apply_filters
from careerhub.modules.jobs.rounds import open_round
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints
from careerhub.web.shortlist import salary_text

CITIZEN = Eligibility("bachelor", date(2027, 5, 15), "us_citizen", ("US",))


def check(text="", place="Boston, MA", rules=None, me=CITIZEN, **read):
    job = Job(
        company=Company(name="Acme", name_key="acme"),
        title="Mechanical Engineer",
        location=place,
        raw_text=text,
        structured_fields={},
    )
    fields = JobFields(**{"locations": [place], "remote": "onsite", **read})
    return apply_filters(job, fields, HardConstraints(**(rules or {})), me)


@pytest.mark.parametrize(
    "text",
    [
        "The base salary is $85,000 - $95,000. CAD experience (SolidWorks) is required.",
        "Skills: SolidWorks, CAD\n$85,000 - $95,000 a year",
    ],
)
def test_cad_software_is_not_canadian_dollars(text):
    pay = {"salary_min_usd": 85_000, "salary_max_usd": 95_000}
    job = Job(title="Mechanical Engineer", raw_text=text, structured_fields={"fields": pay})
    assert salary_text(job) is not None
    assert not check(text, rules={"min_salary_usd": 100_000}, **pay).passed


@pytest.mark.parametrize(
    "text",
    [
        "For full consideration, apply by December 15, 2026. "
        "Applications will not be accepted after this date.",
        "Apply by December 15, 2026 to receive full consideration. "
        "No applications will be accepted after the deadline.",
        "All applications submitted by the deadline of December 15, 2026 will be given full "
        "consideration.",
    ],
)
def test_a_final_deadline_stays_passed(text):
    day = date(2026, 12, 15)
    assert open_round(text, day, date(2027, 1, 4)) == day


def test_doe_access_authorization_is_not_an_export_license():
    me = Eligibility("bachelor", date(2027, 5, 15), "needs_sponsorship", None)
    text = (
        "U.S. citizenship is required. You must be eligible to obtain and maintain a "
        "DOE Q access authorization."
    )
    result = check(text, me=me, work_authorization="us_citizen_required")
    assert not result.passed, result.uncertain


def test_hybrid_denied_after_the_word():
    text = "This is an onsite role. Hybrid work is not available."
    result = check(text, rules={"onsite_ok": False})
    assert not result.passed, result.uncertain


def test_remote_denied_after_the_word():
    text = "Hybrid in Austin. Requests for more days at home or fully remote work are not accepted."
    result = check(text, "Austin, TX", {"locations": ["Boston, MA"]}, remote="hybrid")
    assert not result.passed, result.uncertain


def test_pounds_beside_a_funding_round_in_dollars():
    text = "Salary: £50,000 - £62,000 a year. We raised a $50M Series B."
    result = check(
        text,
        "London, UK",
        {"locations": ["London"], "min_salary_usd": 65_000},
        salary_min_usd=50_000,
        salary_max_usd=62_000,
    )
    assert result.passed, result.reasons


@pytest.mark.parametrize(
    ("place", "rights"), [("Austin, TX", ("US",)), ("Toronto, Canada", ("CA",))]
)
def test_the_country_is_said(place, rights):
    me = Eligibility("bachelor", date(2027, 5, 15), "needs_sponsorship", rights)
    result = check("We do not sponsor visas.", place, me=me, visa_sponsorship="no")
    assert not [n for n in result.uncertain if "doesn't say for which country" in n]


@pytest.mark.parametrize("city", ["Prague", "Lisbon", "Manila", "Milan", "Taipei"])
def test_a_foreign_capital_is_not_maybe_in_california(city):
    assert not check("", city, {"locations": ["California"]}).passed


@pytest.mark.parametrize(
    "text",
    [
        "The salary is $85,000 - $95,000 CAD.",
        "Salary: CAD $85,000 to $95,000 a year, and we use CAD software.",
        "Pay: \u20ac50,000 - \u20ac60,000. We raised $20 million.",
        "Pay: 85,000 - 95,000 CAD and benefits",
        "Pay: 85k - 95k CAD or more",
    ],
)
def test_other_currencies_are_still_seen(text):
    assert pays_other_money(text)


def test_euros_a_company_raised_do_not_hide_pay_in_dollars():
    assert not pays_other_money("Pay range: 85,000 - 95,000 per year. We raised \u20ac20M.")


def test_none_accepted_after_a_later_date_is_about_that_date():
    text = (
        "For full consideration, apply by December 15, 2026. "
        "Applications will not be accepted after January 31, 2027."
    )
    assert open_round(text, date(2026, 12, 15), date(2027, 1, 4)) == date(2027, 1, 31)


@pytest.mark.parametrize(
    "behind", ["with no travel", "but not for residents of Ohio", "and we don't track hours"]
)
def test_another_no_behind_remote_denies_nothing(behind):
    text = f"Hybrid in Austin, or fully remote {behind}."
    result = check(text, "Austin, TX", {"locations": ["Boston, MA"]}, remote="hybrid")
    assert result.passed, result.reasons


def test_a_state_is_asked_for_by_its_name():
    result = check("", "Springfield", {"locations": ["Massachusetts"]})
    assert result.passed and any("which state" in note for note in result.uncertain)
