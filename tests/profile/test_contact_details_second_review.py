"""What a second review of the privacy fixes found (CH-374). Made-up data."""

from __future__ import annotations

from datetime import date
from typing import Any

import httpx
import pytest
import test_pipeline

from careerhub.core.models import Person
from careerhub.core.storage import session_factory
from careerhub.modules.jobs.extract import posting_hash
from careerhub.modules.jobs.manual import add_job, clean_pasted_again
from careerhub.profile import redact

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
        "Send your resume to Dana Whitfield at dana@acme.example.",
        "Contact: Dana Whitfield, Senior Recruiter, dana@acme.example",
        "Recruiter: Dana Whitfield | dana@acme.example",
        "Dana Whitfield (dana@acme.example)",
        "Recruiter: Dana Whitfield\ndana@acme.example",
    ],
)
def test_a_recruiters_name_beside_an_address_is_removed(text: str) -> None:
    assert "Whitfield" not in redact.redact_public_contacts(text)


def test_a_dash_in_a_pasted_title_costs_no_second_reading(session: Any) -> None:
    job = add_job(
        session, "https://example.com/5", "Acme", "Engineer", "Build models.", OFFLINE
    ).job
    job.title = "Software Engineer \u2013 New Grad"  # as stored before CH-374
    session.commit()
    before = posting_hash(job)
    assert clean_pasted_again(session) == 0
    assert posting_hash(job) == before


def test_a_cleaned_title_is_found_again_under_another_link(session: Any) -> None:
    session.add(Person(full_name="Priya Raman"))
    session.commit()
    given = ("Stripe", "Engineer, Priya Raman's team", "Build models.")
    first = add_job(session, "https://example.com/jobs/4", *given, OFFLINE)
    again = add_job(session, "https://jobs.example.org/view/99", *given, OFFLINE)
    assert first.job.id == again.job.id
