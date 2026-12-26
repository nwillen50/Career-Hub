"""A job is hidden only for a fact its posting states, and pay and scores aren't lost on the way."""

from __future__ import annotations

from datetime import date

import pytest

from careerhub.core.models import Company, Job
from careerhub.modules.jobs import lever
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import FilterResult, apply_filters
from careerhub.modules.jobs.scoring import CriterionScore, ScoreAnswer, combine, facts_line
from careerhub.modules.jobs.visa import visa_flag
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints
from careerhub.profile.rubric import starter_rubric

ME = Eligibility("bachelor", date(2027, 5, 1), "us_citizen", ("US",))
WORDS = ["senior", "staff", "principal", "intern", "ii", "iii"]


def posting(text: str | None = None, title: str = "Software Engineer") -> Job:
    company = Company(name="Acme", name_key="acme")
    return Job(
        company=company,
        title=title,
        location="New York, NY",
        raw_text=text,
        structured_fields={},
    )


def check(text: str, fields: JobFields, me: Eligibility = ME) -> FilterResult:
    return apply_filters(posting(text), fields, HardConstraints(), me)


@pytest.mark.parametrize(
    ("text", "earliest", "latest"),
    [
        ("Open to people within 12 months of graduating.", date(2024, 6, 1), date(2025, 6, 30)),
        ("For final-year students graduating this May or June.", date(2025, 5, 1), None),
        ("You graduate by this June.", None, date(2025, 6, 30)),
    ],
)
def test_a_graduation_year_the_posting_never_states_hides_nothing(
    text: str, earliest: date | None, latest: date | None
) -> None:
    fields = JobFields(graduation_earliest=earliest, graduation_latest=latest or date(2025, 6, 30))
    assert check(text, fields).passed
    job = posting(text)
    job.structured_fields = {"fields": fields.model_dump(mode="json")}
    assert "graduation_latest=unknown" in facts_line(job)


@pytest.mark.parametrize(
    "text", ["Class of 2026 only.", "Class of '26", "Grads of 2025/26", "Graduating in 2026."]
)
def test_a_stated_graduation_year_still_hides(text: str) -> None:
    fields = JobFields(graduation_earliest=date(2026, 1, 1), graduation_latest=date(2026, 12, 31))
    assert not check(text, fields).passed


@pytest.mark.parametrize(
    "title",
    [
        "Software Engineer, Intern/New Grad",
        "2027 Interns & New Grads",
        "Software Engineer - Intern or New Graduate",
        "Software Engineer I/II",
        "Software Engineer I/II/III",
        "Software Engineer I-II",
        "Software Engineer (Entry Level to Senior)",
        "Junior/Senior Engineer",
    ],
)
def test_a_title_that_also_offers_an_early_level_is_not_hidden(title: str) -> None:
    rules = HardConstraints(excluded_title_words=WORDS)
    assert apply_filters(posting(title=title), None, rules).passed


@pytest.mark.parametrize(
    "title",
    [
        "Software Engineer Intern",
        "Senior/Staff Engineer",
        "Senior/Lead Engineer",
        "Engineer II/III",
        "Senior Software Engineer (I/II)",
        "Senior Manager, Intern & New Grad Programs",
        "Intern - Full-Time",
        "Senior Associate",
    ],
)
def test_a_title_with_only_excluded_levels_is_still_hidden(title: str) -> None:
    rules = HardConstraints(excluded_title_words=WORDS)
    assert not apply_filters(posting(title=title), None, rules).passed


def test_an_early_level_you_excluded_too_does_not_save_the_title() -> None:
    rules = HardConstraints(excluded_title_words=["junior", "senior"])
    assert not apply_filters(posting(title="Junior/Senior Engineer"), None, rules).passed


@pytest.mark.parametrize(
    "text",
    [
        "BS/MS/PhD in Computer Science",
        "B.S. or M.S. in a technical field",
        "Bachelor\u2019s or Master\u2019s degree in Computer Science",
        "Bachelor's, Master's, or PhD in Physics",
        "Master's degree, or a Bachelor's degree and 2+ years of experience",
    ],
)
def test_a_posting_that_accepts_a_bachelors_is_not_hidden_for_a_higher_degree(text: str) -> None:
    assert check(text, JobFields(degree_required="master")).passed


@pytest.mark.parametrize(
    "text",
    [
        "Master's degree required.",
        "MS or PhD in Physics",
        "Bachelor's degree in CS or a related field and a Master's degree",
        "Work with MS Office or similar",
    ],
)
def test_a_required_higher_degree_still_hides(text: str) -> None:
    assert not check(text, JobFields(degree_required="master")).passed


def test_us_person_jobs_are_not_hidden_from_someone_authorized_to_work() -> None:
    fields = JobFields(work_authorization="us_citizen_required")
    text = "Applicants must be a U.S. person (US citizen or lawful permanent resident)."
    holder = Eligibility("bachelor", ME.graduation, "work_authorized", ("US",))
    assert check(text, fields, holder).passed
    assert not check("US citizenship is required.", fields, holder).passed
    sponsored = Eligibility("bachelor", ME.graduation, "needs_sponsorship")
    assert not check(text, fields, sponsored).passed


def test_a_us_office_only_the_board_names_removes_the_visa_flag() -> None:
    fields = JobFields(locations=["London, UK"], visa_sponsorship="no")
    assert visa_flag(fields, "New York, NY; London, UK", ["US"]) is None
    rules = HardConstraints(locations=["New York, NY"], hide_no_visa_abroad=True)
    job = posting("We cannot sponsor visas in London.")
    job.location = "New York, NY; London, UK"
    assert apply_filters(job, fields, rules, ME).passed


def test_levers_salary_range_reaches_the_text() -> None:
    record = {
        "id": "x",
        "text": "Analyst",
        "hostedUrl": "https://jobs.lever.co/acme/x",
        "descriptionPlain": "Build things.",
        "salaryDescriptionPlain": "Plus a yearly bonus.",
        "salaryRange": {
            "currency": "USD",
            "interval": "per-year-salary",
            "min": 45000,
            "max": 55000,
        },
    }
    text = lever.normalize(record, "Acme").raw_text
    assert text == (
        "Build things.\nPlus a yearly bonus.\nCompensation: USD 45000 to 55000 per year salary"
    )
    hourly = {"salaryRange": {"interval": "per-hour-wage", "min": 32.5, "max": None}}
    assert lever.pay_text(hourly) == "Compensation: from USD 32.5 per hour wage"
    top = {"salaryRange": {"currency": "USD", "max": 60000}}
    assert lever.pay_text(top) == "Compensation: up to USD 60000"
    for odd in (None, "x", {}, {"min": None, "max": "a"}, {"min": 0, "max": 0}):
        assert lever.pay_text({"salaryRange": odd}) == ""


@pytest.mark.parametrize("form", ["{} (weight 2)", "**{}**", "{}:", "- {}"])
def test_a_criterion_named_with_its_weight_or_marks_is_scored(form: str) -> None:
    rubric = starter_rubric()
    given = [
        CriterionScore(name=form.format(c.name.replace(" ", "_")), score=8) for c in rubric.criteria
    ]
    assert combine(rubric, ScoreAnswer(criteria=given, explanation="x")) == 80.0
