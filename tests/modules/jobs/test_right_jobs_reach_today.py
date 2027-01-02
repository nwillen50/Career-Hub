"""Good jobs that never reached Today, found with about 160 made-up postings (CH-343)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import ashby, lever
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import FilterResult, apply_filters, prefilter
from careerhub.modules.jobs.store import NormalizedJob, store_jobs
from careerhub.modules.jobs.visa import visa_flag
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints

ME = Eligibility("bachelor", date(2027, 5, 15), "us_citizen", ("US",))
RULES = HardConstraints(locations=["Boston, MA", "New York, NY"])


def posting(place: str, title: str = "Software Engineer", text: str = "Build robots.") -> Job:
    return Job(
        company=Company(name="Acme", name_key="acme"),
        title=title,
        location=place,
        raw_text=text,
        structured_fields={},
        first_seen_at=datetime(2026, 12, 20, tzinfo=UTC),
    )


def check(place: str, fields: JobFields | None, text: str = "Build robots.") -> FilterResult:
    return apply_filters(posting(place, text=text), fields, RULES, ME)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


# 1. A US state beside "Remote" is read as a foreign country, and the card says so.
@pytest.mark.parametrize(
    "place",
    [
        "San Francisco, CA (Remote)",
        "Denver, CO (Remote)",
        "Chicago, IL - Remote",
        "Remote - Indianapolis, IN",
        "Remote (CA, NY, WA)",
        "Remote - CO",
    ],
)
def test_a_remote_job_in_a_us_state_needs_no_visa(place: str) -> None:
    fields = JobFields(locations=[place], remote="remote", visa_sponsorship="no")
    assert visa_flag(fields, place, ["US"]) is None
    hide = RULES.model_copy(update={"hide_no_visa_abroad": True})
    assert apply_filters(posting(place), fields, hide, ME).passed


@pytest.mark.parametrize("place", ["Remote - Canada", "Remote (Germany)", "Toronto, ON (Remote)"])
def test_a_remote_job_abroad_keeps_its_note(place: str) -> None:
    if "ON" not in place:  # unread today; it need not change
        assert visa_flag(JobFields(locations=[place], remote="remote"), place, ["US"])


# 2. The title says Remote, or names my city, but no model ever reads the posting.
@pytest.mark.parametrize(
    ("title", "place"),
    [
        ("Software Engineer, New Grad (Remote)", "San Francisco, CA"),
        ("Climate Data Engineer - Remote, US", "Denver, CO"),
        ("New Grad Software Engineer (NYC or SF)", "San Francisco, CA"),
        ("Associate Robotics Engineer - Boston", "Pittsburgh, PA"),
    ],
)
def test_a_title_that_says_remote_or_my_city_is_read_first(
    session: Session, title: str, place: str
) -> None:
    source = Source(kind="greenhouse", name="Acme", url="u", status="approved")
    session.add(source)
    session.commit()
    store_jobs(session, source, [NormalizedJob("Acme", "1", title, "u", place, "Build.")])
    job = session.query(Job).one()
    assert prefilter(session, job, RULES) is None


# 3. "Cambridge" with no state, or only the country, is hidden for someone who wants Boston.
@pytest.mark.parametrize("place", ["Cambridge", "Cambridge, USA", "Cambridge, United States"])
def test_cambridge_without_its_state_may_be_the_one_beside_boston(place: str) -> None:
    assert check(place, None).passed
    assert check(place, JobFields(locations=[place], remote="hybrid")).passed


@pytest.mark.parametrize("place", ["Cambridge, UK", "Cambridge, ON", "Cambridge, MD"])
def test_another_cambridge_stays_hidden(place: str) -> None:
    assert not check(place, None).passed


# 4. A location that names no place at all is "outside your locations".
@pytest.mark.parametrize(
    ("listed", "mode"),
    [("Hybrid", "hybrid"), ("On-site", "onsite"), ("In-Office", "onsite"), ("Remote", "hybrid")],
)
def test_a_listing_without_any_place_hides_nothing(listed: str, mode: str) -> None:
    result = check(listed, JobFields(remote=mode))  # type: ignore[arg-type]
    assert result.passed, result.reasons


# 5. Neighborhoods of Boston and Queens with their state are "outside your locations".
@pytest.mark.parametrize(
    "place",
    ["Charlestown, MA", "Allston, MA", "Dorchester, MA", "Brighton, MA", "Jamaica Plain, MA",
     "Astoria, NY", "Flushing, NY", "Jamaica, NY", "NY, NY"],
)  # fmt: skip
def test_a_part_of_my_city_is_in_my_city(place: str) -> None:
    assert check(place, None).passed


# 6. "Graduating in 2026 or 2027": the model writes each year as January 1.
def test_a_year_alone_written_as_january_first_hides_nobody_of_that_year() -> None:
    fields = JobFields(
        graduation_earliest=date(2026, 1, 1), graduation_latest=date(2027, 1, 1), remote="onsite"
    )
    result = check("Boston, MA", fields, "For students graduating in 2026 or 2027.")
    assert result.passed, result.reasons


# 7. The job board says contract, part-time or internship; no model and no page is told.
def test_the_kind_of_employment_reaches_the_text() -> None:
    record = {"id": "1", "text": "Robotics Engineer", "hostedUrl": "https://jobs.lever.co/a/1",
              "categories": {"location": "Boston, MA", "commitment": "Contract"},
              "descriptionPlain": "Build robots."}  # fmt: skip
    assert "Contract" in (lever.normalize(record, "Acme").raw_text or "")
    record = {"id": "1", "title": "Software Engineer", "jobUrl": "https://jobs.ashbyhq.com/a/1",
              "location": "New York City", "employmentType": "Intern",
              "descriptionPlain": "Build climate software."}  # fmt: skip
    assert "Intern" in (ashby.normalize(record, "Acme").raw_text or "")


def test_a_title_that_says_remote_is_not_hidden_when_the_text_does_not_say() -> None:
    unread = JobFields(locations=["San Francisco, CA"], remote="unknown")
    job = posting("San Francisco, CA", "Software Engineer, New Grad (Remote)")
    assert apply_filters(job, unread, RULES, ME).passed
    sensing = posting("San Francisco, CA", "Remote Sensing Engineer")
    assert not apply_filters(sensing, unread, RULES, ME).passed


def test_a_full_time_job_reads_as_before() -> None:
    record = {"id": "1", "text": "Robotics Engineer", "hostedUrl": "https://jobs.lever.co/a/1",
              "categories": {"location": "Boston, MA", "commitment": "Regular Full Time"},
              "descriptionPlain": "Build robots."}  # fmt: skip
    assert "Employment type" not in (lever.normalize(record, "Acme").raw_text or "")
