"""Gaps an independent review found in the title and misread-value rules (bug CH-228)."""

from __future__ import annotations

from datetime import date

import pytest

from careerhub.core.models import Company, Job
from careerhub.modules.conversation import _job_block
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import FilterResult, apply_filters
from careerhub.modules.jobs.scoring import facts_line
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints
from careerhub.web.shortlist import _salary


def job(title: str = "Engineer", fields: JobFields | None = None) -> Job:
    saved = {"fields": fields.model_dump(mode="json")} if fields else {}
    company = Company(name="Acme", name_key="acme")
    return Job(company=company, title=title, location="Boston, MA", structured_fields=saved)


def excluding(entry: str, title: str) -> FilterResult:
    return apply_filters(job(title), None, HardConstraints(excluded_title_words=[entry]))


@pytest.mark.parametrize(
    "entry, title",
    [
        ("research and development", "Research & Development Engineer"),
        ("sales & marketing", "Sales and Marketing Associate"),
        ("R&D", "R&D Engineer"),
        ("verkfræðingur", "Verkfræðingur"),
        ("satıcı", "Satıcı"),
        ("senior / staff", "Senior Engineer"),
        ("CI/CD", "CI/CD Engineer"),
        ("vice president", "Vice President/General Manager"),
        ("part-time", "Engineer (Part-Time)"),
    ],
)
def test_an_exclusion_that_plainly_applies_still_rejects(entry: str, title: str) -> None:
    assert not excluding(entry, title).passed


@pytest.mark.parametrize(
    "title",
    [
        "Software Engineer, Data\u2014Entry Level",
        "Software Engineer, Data- Entry Level",
        "Software Engineer, Data/Entry Level",
        "Data\uff08Entry Level\uff09",
        "Engineer, Data \u5206\u6790 Entry",
    ],
)
def test_words_split_by_punctuation_are_flagged_not_rejected(title: str) -> None:
    result = excluding("data entry", title)
    assert result.passed
    assert result.uncertain == [
        "the title has the words of 'data entry', which you excluded, but split by punctuation"
    ]


def test_and_keeps_two_words_apart() -> None:
    assert excluding("data entry", "Software Engineer, Data & Entry Level").passed


def test_one_side_of_a_slashed_entry_is_flagged() -> None:
    result = excluding("senior/staff", "Senior Engineer")
    assert result.passed and "part of your excluded entry 'senior/staff'" in result.uncertain[0]


PAY = HardConstraints(min_salary_usd=90_000)


@pytest.mark.parametrize("low, high", [(10_000, 12_000), (8_000, 15_000), (45, 80_000), (45, None)])
def test_monthly_or_mixed_up_pay_never_rejects(low: int, high: int | None) -> None:
    fields = JobFields(salary_min_usd=low, salary_max_usd=high)
    result = apply_filters(job(), fields, PAY)
    assert result.passed and any("yearly range" in note for note in result.uncertain)


def test_the_note_on_a_contradictory_range_shows_both_numbers() -> None:
    fields = JobFields(salary_min_usd=120_000, salary_max_usd=80_000)
    assert any("$120,000 to $80,000" in n for n in apply_filters(job(), fields, PAY).uncertain)


@pytest.mark.parametrize("low, notes", [(120_000, 0), (60_000, 1)])
def test_a_minimum_alone_is_not_called_no_salary(low: int, notes: int) -> None:
    result = apply_filters(job(), JobFields(salary_min_usd=low), PAY)
    assert result.passed
    assert sum("pay starts at" in note for note in result.uncertain) == notes
    assert "no salary was listed" not in result.uncertain


def test_a_top_of_zero_keeps_the_stated_minimum() -> None:
    fields = JobFields(salary_min_usd=95_000, salary_max_usd=0)
    result = apply_filters(job(), fields, PAY)
    assert result.passed and not any("pay" in note for note in result.uncertain)
    assert _salary(job(fields=fields)) == "from $95,000"


def test_a_range_from_zero_is_judged_by_its_top() -> None:
    fields = JobFields(salary_min_usd=0, salary_max_usd=40_000)
    assert not apply_filters(job(), fields, PAY).passed


ME = Eligibility(graduation=date(2027, 5, 1))


@pytest.mark.parametrize(
    "earliest, latest, passes",
    [
        (date(2027, 5, 15), date(2027, 8, 31), True),  # May is May, whatever the day
        (date(2027, 1, 1), date(2027, 1, 1), True),  # a misread "class of 2027"
        (date(2027, 6, 1), date(2027, 8, 31), False),
        (date(2026, 1, 1), date(2027, 4, 30), False),
        (None, date(2026, 12, 31), False),
    ],
)
def test_graduation_windows(earliest: date | None, latest: date | None, passes: bool) -> None:
    fields = JobFields(graduation_earliest=earliest, graduation_latest=latest)
    assert apply_filters(job(), fields, HardConstraints(), ME).passed is passes


@pytest.mark.parametrize("low, high", [(40, 45), (None, 120), (120_000, 80_000), (None, 0)])
def test_misread_pay_is_not_shown_scored_or_discussed(low: int | None, high: int) -> None:
    listed = job(fields=JobFields(salary_min_usd=low, salary_max_usd=high))
    assert _salary(listed) is None
    assert "salary_min_usd=unknown, salary_max_usd=unknown" in facts_line(listed)
    assert "salary" not in _job_block(listed, None, None)
    assert listed.structured_fields["fields"]["salary_max_usd"] == high  # the answer is kept


def test_a_contradictory_graduation_window_is_not_scored() -> None:
    fields = JobFields(graduation_earliest=date(2028, 1, 1), graduation_latest=date(2026, 1, 1))
    assert "graduation_earliest=unknown, graduation_latest=unknown" in facts_line(
        job(fields=fields)
    )


def test_believable_facts_reach_the_page_and_the_score() -> None:
    fields = JobFields(
        salary_min_usd=90_000,
        salary_max_usd=120_000,
        graduation_earliest=date(2027, 1, 1),
        graduation_latest=date(2027, 8, 31),
    )
    listed = job(fields=fields)
    assert _salary(listed) == "$90,000 to $120,000"
    assert "salary_min_usd=90000" in facts_line(listed)
    assert "graduation_latest=2027-08-31" in facts_line(listed)
