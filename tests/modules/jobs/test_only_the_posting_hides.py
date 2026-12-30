"""A job is hidden for a degree, a date or a permit only when the posting rules you out (CH-346)."""

from __future__ import annotations

from datetime import date

import pytest
from test_rank_pairs import DOC, GOOD, PAIRS, RUBRIC, Scripted, no_contacts

from careerhub.core.models import Company, Job
from careerhub.llm import LLMRequest, LLMResponse, Router
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import apply_filters
from careerhub.modules.jobs.rank_evals import LabeledPosting, run_ranking_eval
from careerhub.modules.jobs.rank_pairs import load_pairs, run_pair_eval
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints, Preferences

MAY = date(2027, 5, 1)
STUDENTS = "New Grad Engineer. For students graduating in 2026 or 2027.\n"


def hidden(text: str, me: Eligibility | None = None, **fields: object) -> bool:
    job = Job(title="Engineer", raw_text=text, company=Company(name="Acme"))
    me = me or Eligibility("bachelor", MAY, "us_citizen", ("US",))
    return not apply_filters(job, JobFields.model_validate(fields), HardConstraints(), me).passed


@pytest.mark.parametrize(
    "line",
    [
        "",
        "Apply by January 15, 2027.",
        "Students can apply until January 2027.",
        "The role starts in January 2027.",
        "Interviews begin in January.",
        "Apply by 01/15/2027. Posted 11/1/2026.",
        "Offices closed for the 1/1 holiday.",
        "We use janitor tooling.",
    ],
)
def test_another_date_in_january_does_not_hide_graduates_of_the_last_year(line: str) -> None:
    window = {"graduation_earliest": "2026-01-01", "graduation_latest": "2027-01-01"}
    assert not hidden(STUDENTS + line, **window)


@pytest.mark.parametrize(
    "text",
    [
        "Must have graduated by January 1, 2027.",
        "You graduate between December 2025 and January 2027.",
        "Graduation window: 12/2025 - 1/2027",
        "Graduation date\nBefore 01/01/2027",
        "Degree completed by Jan. 1st, 2027",
    ],
)
def test_a_real_limit_in_january_still_hides(text: str) -> None:
    assert hidden(text, graduation_latest="2027-01-01")


def test_the_year_of_a_closing_date_is_not_a_graduation_year() -> None:
    window = {"graduation_earliest": "2025-12-01", "graduation_latest": "2026-12-31"}
    assert not hidden("Recent graduates welcome.\nApplications close December 15, 2026.", **window)
    assert not hidden("You graduated lately. Posted December 1, 2026.", **window)
    assert hidden("Recent graduates welcome.\nDecember 2025 to December 2026.", **window)


@pytest.mark.parametrize(
    ("text", "read_as"),
    [
        ("BS, MS, PhD in CS", "phd"),
        ("Bachelor's, Master's and PhD students are welcome", "phd"),
        ("Bachelor's and Master's students welcome", "master"),
        ("B.S.E. or M.S.E.", "master"),
        ("Bachelor's degree required; Master's preferred.", "master"),
        ("B.S. (M.S. preferred)", "master"),
        ("Bachelor's degree with 2 years of experience; or Master's degree", "master"),
        ("Master's degree or equivalent practical experience.", "master"),
        ("Master's degree required, or equivalent experience.", "master"),
    ],
)
def test_a_bachelors_is_enough_when_the_posting_says_so(text: str, read_as: str) -> None:
    assert not hidden(text, degree_required=read_as)


@pytest.mark.parametrize(
    ("text", "read_as"),
    [
        ("Master's degree required.", "master"),
        ("Bachelor's and Master's degree required.", "master"),
        ("MS or PhD in Machine Learning required.", "phd"),
        ("Master's degree required. Equivalent experience is not accepted.", "master"),
        ("Master's degree or equivalent.", "master"),
        ("PhD required; Master's preferred.", "phd"),
    ],
)
def test_a_degree_you_lack_still_hides(text: str, read_as: str) -> None:
    assert hidden(text, degree_required=read_as)


def test_a_masters_is_enough_for_ms_or_phd() -> None:
    me = Eligibility("master", MAY, "us_citizen", ("US",))
    for text in (
        "MS or PhD in Machine Learning required.",
        "MS/PhD in ML.",
        "PhD, or Master's with 2 years of experience.",
        "Currently pursuing a Master's or PhD.",
    ):
        assert not hidden(text, me, degree_required="phd"), text
    assert hidden("PhD required.", me, degree_required="phd")


@pytest.mark.parametrize(
    ("text", "hides"),
    [
        ("U.S. citizenship or permanent residency required.", False),
        ("Must be a U.S. citizen or hold lawful permanent residence.", False),
        ("Must be a United States person under ITAR.", False),
        ("U.S. citizens only.", True),
        ("U.S. citizens only. We do not sponsor permanent residency.", True),
        ("U.S. citizens only. No permanent residency sponsorship.", True),
        ("U.S. citizens only. Permanent residency is not sufficient.", True),
    ],
)
def test_green_card_holders_see_jobs_open_to_them(text: str, hides: bool) -> None:
    me = Eligibility("bachelor", MAY, "work_authorized", ("US",))
    assert hidden(text, me, work_authorization="us_citizen_required") is hides


def test_the_ranking_eval_reports_a_great_job_hidden_before_it_is_read() -> None:
    case = LabeledPosting(
        id="a", company="Acme", title="Engineer", location="Austin, TX", label="great", reason="r",
        text="This role is fully remote within the US.",
    )  # fmt: skip
    limits = HardConstraints(locations=["Boston, MA"])
    model = Router([Scripted({"": 9})])
    report = run_ranking_eval(no_contacts(), model, [case], DOC, RUBRIC, limits, ["m"], ["m"])
    assert report.great_filtered_out == ["a"] and not report.passed


def test_the_pair_eval_tells_the_model_your_minimum_pay() -> None:
    asked: list[str] = []

    class Listening(Scripted):
        def complete(self, request: LLMRequest) -> LLMResponse:
            asked.append(request.prompt)
            return super().complete(request)

    limits = HardConstraints(min_salary_usd=81_000)
    run_pair_eval(
        no_contacts(), Router([Listening(GOOD)]), load_pairs(PAIRS), DOC, RUBRIC, HardConstraints(),
        ["m"], ["m"], Preferences(hard_constraints=limits),
    )  # fmt: skip
    assert any("81,000" in prompt or "81000" in prompt for prompt in asked)
