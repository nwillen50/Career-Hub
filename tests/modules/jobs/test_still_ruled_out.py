"""What still rules a job out, and which deadline counts (CH-366). Everything here is made up."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import pytest
import test_pipeline
from sqlalchemy import select

from careerhub.core.models import Company, Job, Source
from careerhub.core.storage import session_factory
from careerhub.llm import Router
from careerhub.llm.fake import FakeProvider
from careerhub.modules.jobs.extract import JobFields, extract_and_save
from careerhub.modules.jobs.filters import FilterResult, apply_filters
from careerhub.modules.jobs.greenhouse import html_to_text, normalize
from careerhub.modules.jobs.rounds import open_round
from careerhub.modules.jobs.store import store_jobs
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints

env = test_pipeline.env
NOW = datetime(2027, 1, 4, 12, tzinfo=UTC)
MAY = Eligibility("bachelor", date(2027, 5, 15), "us_citizen", ("US",))
DECEMBER = Eligibility("bachelor", date(2026, 12, 18), "us_citizen", ("US",))
RULES = HardConstraints(locations=["Boston, MA"], min_salary_usd=60_000)


def check(text: str, me: Eligibility = MAY, **read: Any) -> FilterResult:
    job = Job(company=Company(name="Acme", name_key="acme"), title="Analyst",
              location="Boston, MA", raw_text=text, structured_fields={})  # fmt: skip
    return apply_filters(
        job, JobFields(locations=["Boston, MA"], remote="onsite", **read), RULES, me
    )


@pytest.mark.parametrize(
    "text",
    [
        "Master's degree in statistics (PhD preferred)",
        "Master's degree in statistics with PhD preferred",
        "MS in statistics with Python experience preferred",
    ],
)
def test_another_thing_preferred_in_the_sentence(text: str) -> None:
    assert not check(text, degree_required="master").passed


@pytest.mark.parametrize(
    "body",
    [
        "<p>Preferred skills: Python</p><p>Education: Master's degree in statistics</p>",
        "<p>Bonus: 10% a year</p><p>Education: Master's degree in statistics</p>",
        "<h3>Preferred qualifications</h3><ul><li>Python</li></ul>"
        "<h3>Education</h3><ul><li>Master's degree in statistics</li></ul>",
        "<h3>Required and preferred qualifications:</h3>"
        "<ul><li>Master's degree in statistics</li></ul>",
    ],
)
def test_the_part_after_a_preferred_heading(body: str) -> None:
    assert not check(html_to_text(body), degree_required="master").passed


@pytest.mark.parametrize(
    "more",
    [
        "You will manage grants of $10,000 to $250,000.",
        "We pay for life insurance of $50,000 to $300,000.",
        "Our customers pay $5K to $500K a year.",
    ],
)
def test_a_range_that_is_not_pay(more: str) -> None:
    text = f"Salary: $52,000 - $58,000. {more}"
    assert not check(text, salary_min_usd=52_000, salary_max_usd=58_000).passed


@pytest.mark.parametrize(
    ("text", "latest"),
    [
        ("You must graduate between January and June 2027.", date(2027, 6, 30)),
        ("Only for Spring 2027 graduates.", date(2027, 5, 31)),
    ],
)
def test_a_window_from_january_is_not_a_class(text: str, latest: date) -> None:
    read = {"graduation_earliest": date(2027, 1, 1), "graduation_latest": latest}
    assert not check(text, DECEMBER, **read).passed


@pytest.mark.parametrize(
    ("text", "latest"),
    [
        ("You must graduate by October 2026 to start fall 2026.", date(2026, 10, 31)),
        ("Fall 2026 graduate program. Finish your degree by September 2026.", date(2026, 9, 30)),
    ],
)
def test_a_stated_month_before_a_fall_start(text: str, latest: date) -> None:
    assert not check(text, DECEMBER, graduation_latest=latest).passed


def rounds(text: str) -> date | None:
    return open_round(text, date(2026, 10, 15), NOW.date())


@pytest.mark.parametrize(
    "text",
    [
        "Early applications are encouraged, the deadline is October 15, 2026.",
        "Early application is advised: apply by October 15, 2026.",
        "First-round interviews follow the October 15, 2026 deadline.",
        "Priority deadline September 1, final deadline October 15.",
    ],
)
def test_a_final_deadline_near_early_words(text: str) -> None:
    assert rounds(text) == date(2026, 10, 15)


@pytest.mark.parametrize(
    "text",
    [
        "Round 1: October 15, 2026; Round 2: November 20, 2026",
        "Priority deadline: October 15, 2026. Final deadline: November 20, 2026.",
        "Priority deadline: October 15, 2026. Applications close November 20, 2026.",
    ],
)
def test_every_round_has_passed(text: str) -> None:
    found = rounds(text)
    assert found is not None and found < NOW.date()


@pytest.mark.parametrize(
    "text",
    [
        "Round 1: October 15; Round 2: January 20",
        "Priority deadline: October 15, 2026. Applications close January 20, 2027.",
        "Round 1: October 15, 2026; Round 2: 1/20/2027",
    ],
)
def test_the_next_round_as_postings_write_it(text: str) -> None:
    assert rounds(text) == date(2027, 1, 20)


def _reread(env: Any, monkeypatch: pytest.MonkeyPatch, body: str, second: datetime) -> Any:
    """Read a posting on October 1, look again on January 4, and read its edit at `second`."""
    engine, _ = env
    clock = [datetime(2026, 10, 1, 12, tzinfo=UTC)]
    monkeypatch.setattr("careerhub.modules.jobs.extract.utcnow", lambda: clock[0])
    router = Router([FakeProvider("m", replies=[
        json.dumps({"level": "entry", "deadline": "2026-10-15"}),
        json.dumps({"level": "entry", "deadline": "2026-10-15"})])])  # fmt: skip
    with session_factory(engine)() as session:
        source = session.scalars(select(Source)).first()
        assert source is not None
        record = {"id": 1, "title": "Analyst", "absolute_url": "https://jobs.example/1",
                  "location": {"name": "Boston, MA"}, "content": body}  # fmt: skip
        store_jobs(session, source, [normalize(record, "Acme")], clock[0])
        job = session.scalars(select(Job)).one()
        job.posted_on = date(2026, 9, 28)
        seen = []
        for now, edit in ((clock[0], ""), (NOW, ""), (second, " Now with snacks.")):
            clock[0] = now
            job.raw_text = (job.raw_text or "") + edit
            if edit:
                job.posted_on = now.date()
            extract_and_save(session, router, job, ["m"])
            seen.append(job.structured_fields["fields"]["deadline"])
        return seen


def test_an_edit_after_the_last_round(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    body = "Round 1: October 15, 2026; Round 2: January 20, 2027."
    seen = _reread(env, monkeypatch, body, datetime(2027, 2, 1, 12, tzinfo=UTC))
    assert seen == ["2026-10-15", "2027-01-20", "2027-01-20"]


def test_an_edit_after_a_priority_date_without_a_year(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "Priority deadline: October 15, then rolling."
    seen = _reread(env, monkeypatch, body, datetime(2027, 2, 1, 12, tzinfo=UTC))
    assert seen == ["2026-10-15", None, None]
