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
        "You will graduate by January 2027 and can start full-time in February 2027.",
        "To apply, you must have graduated by January 1, 2027.",
        "Apply if you are graduating between December 2025 and January 2027.",
        "We are hiring students who graduate by January 2027 and want startup experience.",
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
        ("Required Education: Bachelor's degree\nPreferred Education: Master's degree", "master"),
        ("BSEE with 2 years, or MSEE", "master"),
        ("Master's degree in statistics or comparable experience", "master"),
        ("We are in Cambridge, MA.\nBS required. MS preferred.", "master"),
        (
            "Bachelor's degree in CS\nMaster's degree in a related field strongly preferred",
            "master",
        ),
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
        ("PhD in ML required\n3+ years with PyTorch or equivalent deep learning experience", "phd"),
        ("MBA required\nTuition assistance toward a bachelor's, master's or PhD", "master"),
        ("MBA required\nSalesforce or equivalent CRM experience", "master"),
        ("Master's in Accounting; CPA or equivalent certification, audit experience", "master"),
        ("PhD in EE\nOther openings: Engineer (Bachelor's or equivalent experience)", "phd"),
        ("Master's required. We cannot accept equivalent experience.", "master"),
        ("Master's degree or equivalent experience will not be enough; PhD required", "phd"),
        ("PhD in Biology is required\nYou will mentor undergraduate and PhD students", "phd"),
        ("PhD in Chemistry\nSupervising undergraduate, Master's and PhD students", "phd"),
        ("Bachelor's and Master's degree in Nursing required; PhD preferred", "master"),
        ("Bachelor's in Nursing and Master's degree in Nursing required, PhD preferred.", "master"),
        ("Master's in Economics required. Strong undergraduate record. PhD preferred.", "master"),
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
        "PhD in physics or EE; or an MS and industry experience",
    ):
        assert not hidden(text, me, degree_required="phd"), text
    for text in (
        "PhD required.",
        "PhD in Statistics\nExperience advising Master's and PhD students",
        "PhD in Analytical Chemistry with experience in LC/MS",
        "PhD in Biochemistry, including LC-MS/MS method development",
    ):
        assert hidden(text, me, degree_required="phd"), text


def test_an_associate_sees_a_job_that_takes_experience_instead() -> None:
    me = Eligibility("associate", MAY, "us_citizen", ("US",))
    offers = "Bachelor's degree or an equivalent combination of education and experience."
    assert not hidden(offers, me, degree_required="bachelor")
    assert hidden("Bachelor's degree required.", me, degree_required="bachelor")


@pytest.mark.parametrize(
    ("text", "hides"),
    [
        ("U.S. citizenship or permanent residency required.", False),
        ("Must be a U.S. citizen or hold lawful permanent residence.", False),
        ("Must be a United States person under ITAR.", False),
        ("U.S. citizens only.", True),
        ("Must be legally authorized to work in the United States.", False),
        ("Authorized to work in the US. We hire without regard to race or citizenship.", False),
        ("U.S. citizenship is preferred but no condition.", False),
        ("Only citizens. Non-citizens, including permanent residents, will not be hired.", True),
        ("U.S. citizens only. We do not sponsor permanent residency.", True),
        ("U.S. citizens only. No permanent residency sponsorship.", True),
        ("U.S. citizens only. Permanent residency is not sufficient.", True),
        ("U.S. citizens only. No support for work visas or permanent residency.", True),
        ("Must be a U.S. citizen (permanent residency does not meet this).", True),
        ("U.S. citizens only; lawful permanent residence is insufficient.", True),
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
