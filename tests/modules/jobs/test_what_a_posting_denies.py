"""What a posting denies, last days, other dollars and regions (CH-371). Everything is made up."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.believable import pays_other_money
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import (
    _REMOTE_JOB,
    FilterResult,
    _affirmed,
    apply_filters,
    prefilter,
)
from careerhub.modules.jobs.rounds import open_round
from careerhub.modules.jobs.visa import visa_flag
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints
from careerhub.web.shortlist import salary_text

NOW = datetime(2027, 1, 4, 12, tzinfo=UTC)
ME = Eligibility("bachelor", date(2027, 5, 15), "us_citizen", ("US",))


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def check(text: str, place: str, rules: dict[str, Any], **read: Any) -> FilterResult:
    job = Job(company=Company(name="Acme", name_key="acme"), title="Analyst", location=place,
              raw_text=text, structured_fields={})  # fmt: skip
    fields = JobFields(**{"locations": [place], "remote": "onsite", **read})
    return apply_filters(job, fields, HardConstraints(**rules), ME)


@pytest.mark.parametrize(
    "text",
    [
        "This is not a remote position. You work in our Austin office.",
        "Please note that this is not a fully remote role.",
        "We do not offer fully remote work.",
        "Beware of remote job scams: we never ask for money.",
    ],
)
def test_a_job_that_says_it_is_not_remote_is_not_read(session: Session, text: str) -> None:
    source = Source(kind="greenhouse", name="s", url="u", status="approved")
    firm = Company(name="Acme", name_key="acme")
    session.add_all([source, firm])
    session.flush()
    job = Job(company=firm, source_id=source.id, external_id="1", title="Analyst",
              url="https://x.example/1", location="Austin, TX", dedupe_key="k", raw_text=text,
              first_seen_at=NOW, last_seen_at=NOW, structured_fields={})  # fmt: skip
    session.add(job)
    session.commit()
    assert prefilter(session, job, HardConstraints(locations=["Boston, MA"])) is not None


@pytest.mark.parametrize(
    "text",
    [
        "Applications must be received by December 15, 2026 to be given full consideration. "
        "Late applications will not be accepted.",
        "Apply by December 15, 2026 for full consideration; applications received after this "
        "date will not be considered.",
        "The application deadline is December 15, 2026, and review of applications begins "
        "December 20, 2026.",
    ],
)
def test_a_final_deadline_beside_full_consideration(text: str) -> None:
    day = date(2026, 12, 15)
    assert open_round(text, day, NOW.date()) == day


@pytest.mark.parametrize(
    "pay", ["$85,000 - $95,000 CAD", "CAD $85,000 - $95,000", "$85,000 to $95,000 AUD per year"]
)
def test_a_dollar_sign_with_another_currency(pay: str) -> None:
    text = f"The salary for this role is {pay}."
    fields = {"salary_min_usd": 85_000, "salary_max_usd": 95_000}
    rules = {"locations": ["Toronto, Canada"], "min_salary_usd": 100_000}
    assert check(text, "Toronto, Canada", rules, **fields).passed
    job = Job(title="Analyst", raw_text=text, structured_fields={"fields": fields})
    assert salary_text(job) is None


@pytest.mark.parametrize(
    "text",
    [
        "This is an onsite role, not a hybrid role.",
        "Please note: this is not a hybrid position. You are in the office five days a week.",
    ],
)
def test_not_hybrid_is_not_hybrid(text: str) -> None:
    rules = {"locations": ["Boston, MA"], "onsite_ok": False}
    assert not check(text, "Boston, MA", rules).passed


def test_a_region_is_named_once() -> None:
    fields = JobFields(locations=["Remote - Europe"], remote="remote")
    flag = visa_flag(fields, "Remote - Europe", ["US"])
    assert flag is not None and flag.text.count("Europe") == 1


@pytest.mark.parametrize("country", ["HU", "BG", "HR", "SK", "SI", "LU"])
def test_a_citizen_of_any_eu_country_can_work_in_europe(country: str) -> None:
    fields = JobFields(locations=["Remote - Europe"], remote="remote", visa_sponsorship="no")
    assert visa_flag(fields, "Remote - Europe", [country]) is None


def test_a_known_city_of_the_state_is_simply_there() -> None:
    result = check("Build.", "Boston", {"locations": ["Massachusetts"]})
    assert result.passed
    assert not [note for note in result.uncertain if "doesn't say which city" in note]


@pytest.mark.parametrize(
    "text", ["This is a remote role. We are not a big company.", "The job is fully remote."]
)
def test_what_is_affirmed_still_counts(text: str) -> None:
    assert _affirmed(_REMOTE_JOB, text)


def test_us_dollars_beside_canadian_ones_still_count() -> None:
    assert not pays_other_money("US: $90,000 - $99,000. Canada: $85,000 - $95,000 CAD.")


def test_a_job_without_a_place_gets_no_region_flag() -> None:
    assert visa_flag(JobFields(), None, ["US"]) is None
    assert visa_flag(JobFields(), "", ["US"]) is None
