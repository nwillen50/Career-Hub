"""Good jobs hidden or sent to the end by one reading of a posting (CH-366). Made-up postings."""

from __future__ import annotations

import html
import json
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import test_pipeline
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.models import Assessment, Company, Job, Source
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.storage import session_factory
from careerhub.llm import Router
from careerhub.llm.fake import FakeProvider
from careerhub.modules.jobs.extract import JobFields, _open_round, extract_and_save
from careerhub.modules.jobs.filters import FilterResult, apply_filters, prefilter
from careerhub.modules.jobs.greenhouse import normalize
from careerhub.modules.jobs.store import store_jobs
from careerhub.modules.plan.weekly import build_tasks
from careerhub.pipeline import run_nightly
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints
from careerhub.web.job_detail import gather_job
from careerhub.web.today import gather_today

NOW = datetime(2027, 1, 4, 12, tzinfo=UTC)
MAY = Eligibility("bachelor", date(2027, 5, 15), "us_citizen", ("US",))
DECEMBER = Eligibility("bachelor", date(2026, 12, 18), "us_citizen", ("US",))
BOSTON = HardConstraints(locations=["Boston, MA"])
env = test_pipeline.env


def check(
    text: str, me: Eligibility = MAY, rules: HardConstraints = BOSTON, **read: Any
) -> FilterResult:
    place = read.pop("place", "Boston, MA")
    job = Job(company=Company(name="Acme", name_key="acme"), title="Engineer", location=place,
              raw_text=text, structured_fields={})  # fmt: skip
    return apply_filters(job, JobFields(locations=[place], remote="onsite", **read), rules, me)


def record(number: int, title: str, body: str, place: str = "Boston, MA") -> dict[str, Any]:
    return {"id": number, "title": title, "absolute_url": f"https://jobs.example/{number}",
            "location": {"name": place}, "content": html.escape(body),
            "first_published": "2026-12-28T10:00:00-05:00"}  # fmt: skip


# 1. "Class of 2027" that also says by when, read carefully, hides a December 2026 graduate.
def test_class_of_2027_with_a_last_month_reaches_a_december_graduate(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, data = env
    (data / "profile" / "profile.md").write_text(
        "---\nname: Jane Sample\nskills: [Python]\neducation:\n"
        "  - {school: Example University, degree: BS Computer Science, graduation: 2026-12-18}\n"
        "---\n"
    )
    body = "<p>For the <b>class of 2027</b>. You must complete your degree by August 2027.</p>"
    monkeypatch.setitem(
        test_pipeline.BOARD, "jobs", [record(1, "Software Engineer, New Grad", body)]
    )
    answer = {"level": "new_grad", "locations": ["Boston, MA"], "degree_required": "bachelor",
              "graduation_earliest": "2027-01-01", "graduation_latest": "2027-08-31"}  # fmt: skip
    monkeypatch.setattr(test_pipeline, "EXTRACT", json.dumps(answer))
    run_nightly(engine, InMemoryKeyStore(), test_pipeline.SETTINGS, test_pipeline.handler(), NOW)
    with session_factory(engine)() as session:
        assert [e.title for e in gather_today(session, NOW).jobs] == ["Software Engineer, New Grad"]


@pytest.mark.parametrize(
    ("text", "latest"),
    [
        ("2027 graduates. Any quantitative major.", date(2027, 6, 30)),
        ("New Grad 2027: open to 2027 graduates.", None),
        ("The class of 2027: BA/BS between Dec 2026 and Aug 2027.", date(2027, 8, 31)),
    ],
)
def test_2027_graduates_with_another_end_is_noted(text: str, latest: date | None) -> None:
    read = {"graduation_earliest": date(2027, 1, 1), "graduation_latest": latest}
    result = check(text, DECEMBER, **read)
    assert result.passed, result.reasons


# 2. Several rounds, or a priority date: the job goes last, and the page says it is too late.
@pytest.mark.parametrize(
    "body",
    [
        "<p>Application deadlines</p><ul><li>Round 1: October 15, 2026</li>"
        "<li>Round 2: January 20, 2027</li></ul>",
        "<p>Priority deadline: October 15, 2026. After that, applications are accepted on a "
        "rolling basis until the class is filled.</p>",
    ],
)
def test_a_first_round_that_passed_is_not_the_end(env: Any, body: str) -> None:
    engine, _ = env
    with session_factory(engine)() as session:
        job, other = _two_scored(session, body, "2026-10-15")
        today = gather_today(session, NOW)
        notes = gather_job(session, job.id, NOW).footnotes  # type: ignore[union-attr]
        planned = {task.job_id for task in build_tasks(session, ZoneInfo("UTC"), now=NOW)}
        assert [e.job_id for e in today.jobs] == [job.id, other.id]
        assert not [note for note in notes if "has passed" in note]
        assert job.id in planned


def _two_scored(session: Session, body: str, deadline: str) -> tuple[Job, Job]:
    """Save the job in question (score 90) and a weaker one (score 40)."""
    source = session.scalars(select(Source)).first()
    assert source is not None
    records = [record(1, "Associate Consultant", body), record(2, "Filing Clerk", "<p>File.</p>")]
    store_jobs(session, source, [normalize(r, "Acme") for r in records], NOW)
    first, second = session.scalars(select(Job).order_by(Job.id)).all()
    for job, when, score in ((first, deadline, 90.0), (second, None, 40.0)):
        reply = json.dumps({"level": "entry", "deadline": when})
        extract_and_save(session, Router([FakeProvider("m", replies=[reply])]), job, ["m"])
        session.add(Assessment(job_id=job.id, filter_passed=True, filter_results={},
                               fit_score=score, explanation="Fits."))  # fmt: skip
    session.commit()
    return first, second


# 3. Pay by place: the range of another state hides the job.
@pytest.mark.parametrize(
    "text",
    [
        "Salary by location:\nColorado: $52,000 - $58,000\nBoston: $72,000 - $85,000",
        "Zone 2: $52,000 to $58,000. Zone 1 (Boston, New York): $72,000 to $85,000.",
    ],
)
def test_a_higher_range_in_the_posting_is_not_below_the_minimum(text: str) -> None:
    rules = BOSTON.model_copy(update={"min_salary_usd": 60_000})
    result = check(text, rules=rules, salary_min_usd=52_000, salary_max_usd=58_000)
    assert result.passed, result.reasons


# 4. A degree that the posting only prefers, or asks for with less experience, "is required".
@pytest.mark.parametrize(
    "text",
    [
        "Minimum qualifications:\nBachelor's degree\nPreferred qualifications:\nMaster's degree",
        "Minimum: Bachelor's degree\nPreferred: Master's degree in statistics",
        "Master's degree preferred but not required.",
        "Advanced degree preferred.",
        "BS in Biology with 1+ years of experience\nMS in Biology with 0+ years of experience",
        "Bachelor's degree with 1+ years of experience; Master's degree with 0 years.",
    ],
)
def test_a_degree_that_is_not_required_hides_nothing(text: str) -> None:
    result = check(text, degree_required="master")
    assert result.passed, result.reasons


# 5. Cambridge after its country and state, as Workday-style boards write it.
@pytest.mark.parametrize(
    "place", ["United States, Massachusetts, Cambridge", "USA - Massachusetts - Cambridge",
              "USA - MA - Cambridge"]
)  # fmt: skip
def test_cambridge_after_its_state_is_beside_boston(place: str) -> None:
    result = check("Build.", place=place)
    assert result.passed, result.reasons


# 6. Neighborhoods of Boston that the list leaves out are ruled out before any model reads them.
@pytest.mark.parametrize(
    "place", ["Roxbury, MA", "Mattapan, MA", "Roslindale, MA", "Hyde Park, MA", "West Roxbury, MA"]
)
def test_every_part_of_boston_is_in_boston(env: Any, place: str) -> None:
    engine, _ = env
    with session_factory(engine)() as session:
        source = session.scalars(select(Source)).first()
        assert source is not None
        item = normalize(record(1, "Youth Program Coordinator", "<p>Teach.</p>", place), "Acme")
        store_jobs(session, source, [item], NOW)
        assert prefilter(session, session.scalars(select(Job)).one(), BOSTON) is None


# 7. Terms written as seasons: a fall term ends in December, and a spring term in May.
@pytest.mark.parametrize(
    ("me", "text", "earliest", "latest"),
    [
        (DECEMBER, "Open to Fall 2026 graduates.", date(2026, 9, 1), date(2026, 11, 30)),
        (MAY, "For graduates of the spring semester 2027.", date(2027, 1, 1), date(2027, 4, 30)),
    ],
)
def test_the_end_of_a_term_is_when_degrees_are_given(
    me: Eligibility, text: str, earliest: date, latest: date
) -> None:
    result = check(text, me, graduation_earliest=earliest, graduation_latest=latest)
    assert result.passed, result.reasons


# 8. The place alone ruled it out, so nobody read it, yet the page says what it doesn't state.
def test_an_unread_posting_abroad_is_not_said_to_be_silent_about_sponsorship(env: Any) -> None:
    engine, _ = env
    with session_factory(engine)() as session:
        source = session.scalars(select(Source)).first()
        assert source is not None
        item = normalize(record(1, "Engineer", "<p>We sponsor visas.</p>", "London, UK"), "Acme")
        store_jobs(session, source, [item], NOW)
        job = session.scalars(select(Job)).one()
        assert prefilter(session, job, BOSTON) is not None
        page = gather_job(session, job.id, NOW)
        assert page is not None and "not stated" not in (page.visa_flag or "")


# What must stay hidden, and what the new rules must leave alone.
@pytest.mark.parametrize(
    ("text", "needed"),
    [
        ("Required: Master's degree. Preferred: PhD.", "master"),
        ("PhD required, MS preferred.", "master"),
        (
            "Preferred qualifications:\nPython\nRequirements:\nMaster's degree in statistics",
            "master",
        ),
        ("Master's degree with 2+ years of experience.", "master"),
        ("PhD in Chemistry with 0+ years of experience", "phd"),
        ("Desired skills:\nPython\nYou must have a Master's degree", "master"),
    ],
)
def test_a_degree_that_is_required_still_hides(text: str, needed: str) -> None:
    assert not check(text, degree_required=needed).passed


@pytest.mark.parametrize(
    "text",
    [
        "Salary: $52,000 - $58,000",
        "Salary: $52,000 - $58,000, plus a $75,000 quota bonus",
        "Salary: $52,000 - $58,000. We manage $5,000,000 - $80,000,000 portfolios.",
    ],
)
def test_pay_below_the_minimum_still_hides(text: str) -> None:
    rules = BOSTON.model_copy(update={"min_salary_usd": 60_000})
    assert not check(text, rules=rules, salary_min_usd=52_000, salary_max_usd=58_000).passed


def test_a_real_limit_in_the_fall_still_hides() -> None:
    read = {"graduation_earliest": date(2025, 9, 1), "graduation_latest": date(2026, 10, 31)}
    text = "You must graduate by October 2026. The role starts in fall 2026."
    assert not check(text, DECEMBER, **read).passed


def test_cambridge_in_another_state_is_not_beside_boston() -> None:
    assert not check("Build.", place="USA - Maryland - Cambridge").passed


def rounds(text: str, now: datetime, monkeypatch: pytest.MonkeyPatch, day: date) -> date | None:
    monkeypatch.setattr("careerhub.modules.jobs.extract.utcnow", lambda: now)
    return _open_round(Job(title="Analyst", raw_text=text), day)


def test_the_round_that_is_open_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "Round 1: October 15, 2026\nRound 2: January 20, 2027\nFinal round: March 1, 2027"
    first, second = date(2026, 10, 15), date(2027, 1, 20)
    october, january = datetime(2026, 10, 15, 12, tzinfo=UTC), datetime(2027, 1, 4, tzinfo=UTC)
    assert rounds(text, october, monkeypatch, first) == first  # due today
    assert rounds(text, january, monkeypatch, first) == second
    assert rounds(text, january, monkeypatch, second) == second
    spring = datetime(2027, 4, 1, 12, tzinfo=UTC)
    assert rounds(text, spring, monkeypatch, date(2027, 3, 1)) == date(2027, 3, 1)  # it is over


@pytest.mark.parametrize(
    "text",
    [
        "Apply by October 15, 2026.",
        "Early career program. Apply by October 15, 2026.",
        "Priority deadline: September 1, 2026. Final deadline: October 15, 2026.",
    ],
)
def test_a_real_deadline_that_passed_stays_passed(
    text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = date(2026, 10, 15)
    assert rounds(text, datetime(2027, 1, 4, tzinfo=UTC), monkeypatch, day) == day
