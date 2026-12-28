"""Regressions found reviewing CH-310 and CH-311. Everyone here is made up."""

from __future__ import annotations

from pathlib import Path

import pytest

from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Person
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.storage import open_database, session_factory
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import apply_filters
from careerhub.modules.jobs.visa import visa_flag
from careerhub.profile.contact_names import without_contacts
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints
from careerhub.profile.redact import personal_text


@pytest.mark.parametrize(
    ("listed", "read"),
    [
        ("Mumbai, IN; Gurgaon, IN", ["Mumbai, India", "Gurgaon, India"]),
        ("Tel Aviv, IL; Haifa, IL", ["Tel Aviv, Israel", "Haifa, Israel"]),
    ],
)
def test_a_country_code_on_the_board_is_not_an_office_in_a_us_state(
    listed: str, read: list[str]
) -> None:
    flag = visa_flag(JobFields(locations=read, visa_sponsorship="no"), listed, ("US",))
    assert flag is not None and flag.posting_refuses


@pytest.mark.parametrize(
    ("contact", "asked"),
    [
        ("J.D. Example MBA", "J.D. Example"),
        ("J.R. Example PhD", "J.R. Example"),
        ("JD Example MBA", "JD Example"),
        ("Dr. J.D. Example MBA", "J.D. Example"),
    ],
)
def test_a_contact_known_by_initials_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contact: str, asked: str
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_database(InMemoryKeyStore())
    migrate(engine)
    with session_factory(engine)() as session:
        session.add(Person(full_name=contact))
        session.commit()
        assert "Example" not in without_contacts(session, f"Did {asked} leave?")


@pytest.mark.parametrize(
    "text",
    [
        "US citizenship is required. Green card holders are not eligible.",
        "Must be a U.S. citizen (no permanent residents).",
        "Must be a US citizen; permanent residents cannot be considered.",
    ],
)
def test_a_posting_that_rules_out_permanent_residents_is_for_citizens(text: str) -> None:
    job = Job(title="Engineer", raw_text=text, company=Company(name="Acme"))
    fields = JobFields(work_authorization="us_citizen_required")
    me = Eligibility(work_authorization="work_authorized")
    assert not apply_filters(job, fields, HardConstraints(), me).passed


@pytest.mark.parametrize(
    "text",
    [
        "US citizens or permanent residents only, we cannot sponsor visas.",
        "Open to US citizens and green card holders, not visa holders.",
        "Must be a U.S. person. No green card sponsorship.",
    ],
)
def test_a_posting_open_to_permanent_residents_is_only_noted(text: str) -> None:
    job = Job(title="Engineer", raw_text=text, company=Company(name="Acme"))
    fields = JobFields(work_authorization="us_citizen_required")
    me = Eligibility(work_authorization="work_authorized")
    assert apply_filters(job, fields, HardConstraints(), me).passed


@pytest.mark.parametrize(
    "text",
    [
        "Birthday & Anniversary Reminder App: React, 12 Jan 2024",
        "Birthday and Event Planner App, 12 Jan 2024",
        "DOB/HPD Permit Dashboard: Python, 12 Jan 2024",
    ],
)
def test_a_project_about_birthdays_keeps_its_name_and_date(text: str) -> None:
    assert personal_text(text, "Jane Sample") == text
