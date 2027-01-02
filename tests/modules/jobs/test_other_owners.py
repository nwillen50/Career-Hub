"""Good jobs hidden, or pages that say something false, for other owners (CH-371). Made up."""

from __future__ import annotations

import html
import json
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
import test_pipeline
from sqlalchemy import select

from careerhub.core.models import Company, Job
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.storage import session_factory
from careerhub.modules.jobs import ashby, lever
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import FilterResult, apply_filters
from careerhub.modules.jobs.rounds import open_round
from careerhub.pipeline import run_nightly
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints
from careerhub.web.job_detail import JobDetail, gather_job
from careerhub.web.shortlist import salary_text
from careerhub.web.today import gather_today

NOW = datetime(2027, 1, 4, 12, tzinfo=UTC)
MAY = date(2027, 5, 15)
CITIZEN = Eligibility("bachelor", MAY, "us_citizen", ("US",))
MASTER = Eligibility("master", MAY, "us_citizen", ("US",))
STUDENT_VISA = Eligibility("bachelor", MAY, "needs_sponsorship", None)
env = test_pipeline.env


def check(
    text: str = "", me: Eligibility = CITIZEN, place: str = "Boston, MA",
    title: str = "Optical Engineer", rules: dict[str, Any] | None = None, **read: Any,
) -> FilterResult:  # fmt: skip
    job = Job(company=Company(name="Acme", name_key="acme"), title=title, location=place,
              raw_text=text, structured_fields={})  # fmt: skip
    fields = JobFields(**{"locations": [place], "remote": "onsite", **read})
    return apply_filters(job, fields, HardConstraints(**(rules or {})), me)


def night(
    env: Any, monkeypatch: pytest.MonkeyPatch, preferences: str,
    postings: list[tuple[str, str, str, dict[str, Any]]],
) -> tuple[dict[str, JobDetail], list[str]]:  # fmt: skip
    """Run one night on (title, place, text, model's answer); return the job pages and Today."""
    engine, data = env
    (data / "profile" / "profile.md").write_text(
        "---\nname: Jane Sample\nskills: [Python]\neducation:\n  - {school: Example University, "
        "degree: BS Engineering Physics, graduation: 2027-05-15}\n---\n"
    )
    (data / "profile" / "preferences.yaml").write_text(preferences)
    board = [
        {"id": n, "title": title, "absolute_url": f"https://jobs.example/{n}",
         "location": {"name": place}, "content": html.escape(f"<p>{text}</p>"),
         "first_published": "2026-12-28T10:00:00-05:00"}
        for n, (title, place, text, _) in enumerate(postings, 1)
    ]  # fmt: skip

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json={"jobs": board})
        prompt = json.loads(request.content)["messages"][-1]["content"]
        found = test_pipeline.SCORE
        if "extract structured facts" in prompt:
            found = next(json.dumps(a) for t, _, _, a in postings if f"\nTitle: {t}\n" in prompt)
        return httpx.Response(200, json={"choices": [{"message": {"content": found}}], "usage": {}})

    monkeypatch.setattr("careerhub.modules.jobs.extract.utcnow", lambda: NOW)
    client = httpx.Client(transport=httpx.MockTransport(answer))
    run_nightly(engine, InMemoryKeyStore(), test_pipeline.SETTINGS, client, NOW)
    with session_factory(engine)() as session:
        pages = {}
        for job in session.scalars(select(Job)):
            page = gather_job(session, job.id, NOW)
            assert page is not None
            pages[job.title] = page
        return pages, [entry.title for entry in gather_today(session, NOW).jobs]


# 1. A whole state as the wanted place, and a board that names only the city.
@pytest.mark.parametrize(
    ("wanted", "place"),
    [
        ("Massachusetts", "Boston"),
        ("Massachusetts", "Greater Boston Area"),
        ("Massachusetts", "Boston, MA (HQ)"),
        ("Massachusetts", "US-MA-Cambridge"),
        ("California", "San Francisco"),
        ("California", "San Francisco Bay Area"),
        ("California", "Palo Alto"),
    ],
)
def test_a_wanted_state_includes_its_cities(wanted: str, place: str) -> None:
    result = check(place=place, rules={"locations": [wanted]})
    assert result.passed, result.reasons


def test_ashbys_boston_is_in_massachusetts() -> None:
    address = {"postalAddress": {"addressLocality": "Boston", "addressRegion": "Massachusetts",
                                 "addressCountry": "USA"}}  # fmt: skip
    found = ashby.normalize(
        {"id": "1", "title": "Laser Engineer", "jobUrl": "https://jobs.example/1",
         "location": "Boston", "address": address}, "Acme"
    )  # fmt: skip
    result = check(place=found.location or "", rules={"locations": ["Massachusetts"]})
    assert result.passed, result.reasons


# 2. Pounds and euros, copied by the model into the fields for US dollars.
def test_pay_in_pounds_does_not_hide_a_job_in_london() -> None:
    result = check("Salary: £50,000 - £62,000 a year.", place="London, UK",
                   rules={"locations": ["London"], "min_salary_usd": 65_000},
                   salary_min_usd=50_000, salary_max_usd=62_000)  # fmt: skip
    assert result.passed, result.reasons


def test_pay_in_euros_is_not_shown_as_dollars() -> None:
    pay = {"currency": "EUR", "min": 60_000, "max": 72_000, "interval": "per-year-salary"}
    found = lever.normalize(
        {"id": "1", "text": "Robotics Engineer", "hostedUrl": "https://jobs.example/1",
         "categories": {"location": "Berlin"}, "salaryRange": pay}, "Acme"
    )  # fmt: skip
    fields = {"salary_min_usd": 60_000, "salary_max_usd": 72_000}
    job = Job(title=found.title, raw_text=found.raw_text, structured_fields={"fields": fields})
    assert salary_text(job) != "$60,000 to $72,000"


# 3. A date after which the job is still open, as labs and universities write it.
@pytest.mark.parametrize(
    "text",
    [
        "For full consideration, apply by December 15, 2026. The position is open until filled.",
        "Applications received by December 15, 2026 will receive full consideration; "
        "applications are accepted until the position is filled.",
        "Review of applications begins December 15, 2026 and continues until the position is "
        "filled.",
    ],
)
def test_a_lab_job_open_until_filled_is_not_over(
    env: Any, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    lab = {"level": "entry", "locations": ["Upton, NY"], "deadline": "2026-12-15"}
    other = {"level": "entry", "locations": ["Upton, NY"]}
    pages, today = night(env, monkeypatch, "hard_constraints: {}\n", [
        ("Beamline Research Associate", "Upton, NY", text, lab),
        ("Filing Clerk", "Upton, NY", "File.", other),
    ])  # fmt: skip
    assert not [n for n in pages["Beamline Research Associate"].footnotes if "has passed" in n]
    assert today[0] == "Beamline Research Associate"  # equal scores: in the board's order


# 4. A posting that offers two ways of working, and a model that can name only one.
@pytest.mark.parametrize(
    ("text", "rules"),
    [
        (
            "This role can be hybrid in Seattle or fully remote within the US.",
            {"hybrid_ok": False, "onsite_ok": False},
        ),
        (
            "You can work hybrid from our Seattle office, or fully remotely.",
            {"locations": ["Boston, MA"]},
        ),
    ],
)
def test_hybrid_or_fully_remote_is_open_to_who_wants_remote(
    text: str, rules: dict[str, Any]
) -> None:
    result = check(text, place="Seattle, WA", rules=rules, remote="hybrid")
    assert result.passed, result.reasons


def test_a_hybrid_job_read_as_onsite_is_not_hidden() -> None:
    text = "This is a hybrid role: three days a week onsite in our Cambridge lab."
    result = check(text, place="Cambridge, MA", remote="onsite",
                   rules={"locations": ["Boston, MA"], "onsite_ok": False})  # fmt: skip
    assert result.passed, result.reasons


# 5. Greenhouse has no field for remote: the board names the head office, the text says remote.
def test_a_fully_remote_job_listed_at_its_head_office_is_read(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rules = "hard_constraints: {locations: ['Boston, MA', 'New York, NY'], remote_ok: true}\n"
    read = {"level": "entry", "locations": ["Denver, CO"], "remote": "remote"}
    text = "This is a fully remote position, open to anyone in the United States."
    pages, _ = night(env, monkeypatch, rules, [("Grid Analyst", "Denver, CO", text, read)])
    assert pages["Grid Analyst"].filter_reasons == []


# 6. A master's student, and "PhD in <a list of fields>, or MS with 3+ years".
@pytest.mark.parametrize(
    "text",
    [
        "PhD in Electrical Engineering, Applied Physics, or a related field with 0+ years, or MS "
        "with 3+ years of experience.",
        "Ph.D. in Physics, Electrical Engineering, Optics, Materials Science or a related field; "
        "or M.S. with 2+ years of experience",
        "PhD in EE or a related field with 0-2 years of experience\n"
        "MS in EE or a related field with 3+ years of experience",
    ],
)
def test_a_masters_with_more_years_is_named_as_enough(text: str) -> None:
    result = check(text, MASTER, degree_required="phd")
    assert result.passed, result.reasons


# 7. The usual ITAR paragraph does not ask for a citizen only.
def test_itar_wording_that_admits_an_authorization_is_noted() -> None:
    text = (
        "ITAR requirements: applicant must be a (i) U.S. citizen or national, (ii) U.S. lawful, "
        "permanent resident (aka green card holder), (iii) Refugee under 8 U.S.C. 1157, or (iv) "
        "Asylee under 8 U.S.C. 1158, or be eligible to obtain the required authorizations from "
        "the U.S. Department of State."
    )
    result = check(text, STUDENT_VISA, work_authorization="us_citizen_required")
    assert result.passed and result.uncertain, result.reasons


# 8. A remote job without a country gets no visa note, even if the posting settles the matter.
def test_a_remote_job_that_will_not_sponsor_is_flagged(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = {"level": "entry", "locations": ["Remote"], "remote": "remote", "visa_sponsorship": "no"}
    pages, _ = night(env, monkeypatch, "work_authorization: needs_sponsorship\n", [
        ("Climate Data Analyst", "Remote", "We do not sponsor work visas.", read),
    ])  # fmt: skip
    page = pages["Climate Data Analyst"]
    assert page.visa_flag or page.filter_uncertain


def test_a_job_only_for_europe_is_flagged_for_a_us_citizen(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = {"level": "entry", "locations": ["Europe"], "remote": "remote",
            "work_authorization": "local_right_to_work_required"}  # fmt: skip
    text = "Work remotely from anywhere in Europe. You must already have the right to work there."
    pages, _ = night(env, monkeypatch, "work_authorization: us_citizen\n", [
        ("Frontend Engineer", "Remote - Europe", text, read),
    ])  # fmt: skip
    page = pages["Frontend Engineer"]
    assert page.visa_flag or page.filter_uncertain


# 9. A title that offers the job with and without the excluded level.
@pytest.mark.parametrize(
    "title",
    [
        "(Senior) Backend Engineer (m/w/d)",
        "Optical Engineer / Senior Optical Engineer",
        "Scientist/Senior Scientist, Protein Design",
    ],
)
def test_the_job_without_the_excluded_level_is_offered_too(title: str) -> None:
    result = check(title=title, rules={"excluded_title_words": ["senior, staff, principal"]})
    assert result.passed, result.reasons


# 10. A lowest pay with no top, which the model gave as both ends.
@pytest.mark.parametrize("text", ["Starting salary: $78,000.", "Salary: from $78,000 a year."])
def test_a_starting_salary_is_not_the_top(text: str) -> None:
    result = check(text, rules={"min_salary_usd": 80_000},
                   salary_min_usd=78_000, salary_max_usd=78_000)  # fmt: skip
    assert result.passed, result.reasons


# What must stay as it was.
@pytest.mark.parametrize(
    ("wanted", "place"),
    [("Massachusetts", "Seattle"), ("Massachusetts", "Tbilisi, Georgia"),
     ("Massachusetts", "Boston, KY"), ("New York, NY", "Rochester, New York"),
     ("California", "London"), ("Massachusetts", "Austin, TX")],
)  # fmt: skip
def test_a_place_elsewhere_is_still_hidden(wanted: str, place: str) -> None:
    assert not check(place=place, rules={"locations": [wanted]}).passed


@pytest.mark.parametrize(
    "title",
    ["Senior/Staff Engineer", "Senior Software Engineer (I/II)", "(Senior) Staff Engineer",
     "Senior Optical Engineer"],
)  # fmt: skip
def test_a_senior_title_is_still_hidden(title: str) -> None:
    rules = {"excluded_title_words": ["senior", "staff", "principal"]}
    assert not check(title=title, rules=rules).passed


@pytest.mark.parametrize(
    "text",
    ["This is a hybrid role in Seattle with occasional remote days.",
     "Hybrid in Seattle. You will lead remote teams."],
)  # fmt: skip
def test_a_hybrid_job_elsewhere_is_still_hidden(text: str) -> None:
    rules = {"locations": ["Boston, MA"]}
    assert not check(text, place="Seattle, WA", rules=rules, remote="hybrid").passed


@pytest.mark.parametrize(
    "text",
    ["Salary: $50,000 - $62,000. Our London office pays in GBP 40,000.",
     "Salary: $50,000 - $62,000"],
)  # fmt: skip
def test_pay_in_dollars_still_counts(text: str) -> None:
    rules = {"min_salary_usd": 65_000}
    assert not check(text, rules=rules, salary_min_usd=50_000, salary_max_usd=62_000).passed


def test_a_plain_salary_is_still_the_top() -> None:
    read = {"salary_min_usd": 78_000, "salary_max_usd": 78_000}
    assert not check("Salary: $78,000.", rules={"min_salary_usd": 80_000}, **read).passed


@pytest.mark.parametrize(
    "text", ["PhD required.", "PhD in Physics required. You will mentor MS students for 2 years."]
)
def test_a_required_doctorate_still_hides(text: str) -> None:
    assert not check(text, MASTER, degree_required="phd").passed


def test_citizens_only_still_hides() -> None:
    text = "U.S. citizenship required."
    assert not check(text, STUDENT_VISA, work_authorization="us_citizen_required").passed


def test_a_closing_date_ends_a_job_also_after_full_consideration() -> None:
    text = "Apply by December 15, 2026 for full consideration. Applications close January 2, 2027."
    assert open_round(text, date(2026, 12, 15), NOW.date()) == date(2027, 1, 2)
    text = "Final deadline: December 15, 2026."
    assert open_round(text, date(2026, 12, 15), NOW.date()) == date(2026, 12, 15)
