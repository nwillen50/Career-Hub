"""What a second review of the filter fixes found (CH-372). Made-up data."""

from __future__ import annotations

from datetime import date
from typing import Any

import httpx
import pytest
import test_pipeline

from careerhub.core.models import Company, Job
from careerhub.core.storage import session_factory
from careerhub.modules.jobs.believable import pays_other_money
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import apply_filters, prefilter
from careerhub.modules.jobs.manual import add_job
from careerhub.modules.jobs.rounds import open_round
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints

env = test_pipeline.env
#: No board knows these companies, and no test may ask the network.
OFFLINE = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
DAY, TODAY = date(2026, 12, 15), date(2027, 1, 2)


@pytest.fixture
def session(env: Any) -> Any:
    with session_factory(env[0])() as session:
        yield session


@pytest.mark.parametrize(
    "text",
    [
        "This is a hybrid role and visa sponsorship is not available.",
        "This is a hybrid position, but we do not currently offer relocation.",
        "This is a hybrid role after your first week of onboarding.",
    ],
)
def test_no_sponsorship_does_not_deny_hybrid(text: str) -> None:
    job = Job(title="Engineer", company=Company(name="Acme", name_key="acme"),
              location="Boston, MA", raw_text=text)  # fmt: skip
    fields = JobFields(locations=["Boston, MA"], remote="onsite")
    result = apply_filters(job, fields, HardConstraints(onsite_ok=False))
    assert result.passed, result.reasons


@pytest.mark.parametrize(
    "text",
    [
        "This is a fully remote position, but visa sponsorship is not available.",
        "This is a fully remote role after two weeks of onboarding in Austin.",
    ],
)
def test_remote_job_is_still_read_when_it_wont_sponsor(session: Any, text: str) -> None:
    job = add_job(session, "https://example.com/r", "Acme", "Engineer", text, OFFLINE).job
    job.location = "Austin, TX, United States"
    wanted = HardConstraints(locations=["Boston, MA"], remote_ok=True)
    assert not prefilter(session, job, wanted, {})


@pytest.mark.parametrize(
    "text",
    [
        "For full consideration, apply by December 15, 2026. Applications will not be accepted "
        "after the position is filled.",
        "For full consideration, apply by December 15, 2026. We will not review applications until "
        "after the deadline.",
    ],
)
def test_an_open_job_stays_open(text: str) -> None:
    assert open_round(text, DAY, TODAY) is None


@pytest.mark.parametrize(
    "text",
    [
        "Compensation: $95,000.00 CAD / year",
        "Pay: $45 CAD/hour",
        "Currency: CAD\n$85,000 - $95,000",
        "Salary in Toronto, CAD $90,000 - $110,000",
        "Salary: 90,000.00 CAD and benefits",
    ],
)
def test_canadian_pay_is_not_shown_as_us_dollars(text: str) -> None:
    assert pays_other_money(text)


def test_usual_itar_words_with_must() -> None:
    me = Eligibility("bachelor", date(2027, 5, 15), "needs_sponsorship", None)
    text = ("Applicants must be a U.S. citizen or must be eligible to obtain the required "
            "authorizations from the U.S. Department of State.")  # fmt: skip
    job = Job(title="Engineer", company=Company(name="A", name_key="a"), location="Boston, MA",
              raw_text=text)  # fmt: skip
    fields = JobFields(locations=["Boston, MA"], work_authorization="us_citizen_required")
    assert apply_filters(job, fields, HardConstraints(), me).passed
