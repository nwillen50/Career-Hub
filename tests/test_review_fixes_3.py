"""Faults an outside review of CH-306 to CH-309 found. Everyone and everything is made up."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Person
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.profile.contact_names import without_contacts
from careerhub.profile.redact import personal_text, transcript_text

sys.path.insert(0, str(Path(__file__).parent / "web"))


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


@pytest.mark.parametrize(
    ("contact", "written"),
    [
        ("T.J. Example", "T.J. Example"),
        ("D'Angelo Example", "D'Angelo Example"),
        ("O'Neil Example", "O’Neil Example"),
        ("John A. Example", "John Example"),
    ],
)
def test_a_contact_with_initials_or_an_apostrophe_stays_here(
    session: Session, contact: str, written: str
) -> None:
    session.add(Person(full_name=contact))
    session.commit()
    asked = without_contacts(session, f"Should I message {written} about Acme?")
    assert asked == "Should I message [contact] about Acme?"


def test_a_contact_whose_last_name_is_a_dash_does_not_break_questions(session: Session) -> None:
    session.add(Person(full_name="Ana -"))
    session.commit()
    assert without_contacts(session, "Which job first?") == "Which job first?"


@pytest.mark.parametrize(
    "text",
    [
        "Born-Oppenheimer MD of 64 atoms, 2024",
        "Born-Haber cycle lab, 12 March 2024",
        "NYC DOB, Data Intern, June 3, 2024 - August 16, 2024",
        "Birthday Reminder App | React, Node | 12 Jan 2024",
    ],
)
def test_work_that_only_sounds_like_a_birth_date_stays(text: str) -> None:
    assert personal_text(text, "Jane Sample") == text
    assert transcript_text(text, "Jane Sample") == text


@pytest.mark.parametrize(
    "text",
    [
        "Intern, 05-20-2024 10 weeks",
        "Degree conferred 05-18-2024 3.92",
        "Research Assistant 06-2024 1000 samples",
        "015.00 015.00",
        "COMP 0015 01 2023 A",
    ],
)
def test_dates_credits_and_courses_that_start_with_0_are_not_phones(text: str) -> None:
    assert personal_text(text, "Jane Sample") == text
    assert transcript_text(text, "Jane Sample") == text


def test_the_end_of_the_labels_does_not_forget_the_skipped_ones(session: Session) -> None:
    from test_reactions import post, web
    from test_today import add_job

    jobs = [add_job(session, number, 90 - number) for number in range(2)]
    client = web(session)
    reply = post(client, "/browse/label", f"job={jobs[1].id}&skip=1&label=okay&reason=")
    page = client.get(reply.headers["location"]).text
    assert "every open job has" not in page and '<a href="/browse/label">Go back' in page


def test_a_page_link_from_yesterday_still_hides_what_was_reacted_to(session: Session) -> None:
    from datetime import timedelta

    from test_today import add_job

    from careerhub.core.models import utcnow
    from careerhub.modules.jobs.reactions import react
    from careerhub.web.browse_view import BrowseQuery, gather_browse

    jobs = [add_job(session, number, 90 - number) for number in range(30)]
    first = gather_browse(session, BrowseQuery(reacted="hide"), utcnow() - timedelta(days=1))
    react(session, jobs[29].id, "not_interested", "pay")
    link = BrowseQuery(reacted="hide", page=2, as_of=first.query.as_of)
    again = gather_browse(session, link)
    assert again.total == 29 and jobs[29].id not in {c.entry.job_id for c in again.cards}


@pytest.mark.parametrize("contact", ["Ana Example MBA", "Dr. Ana Example", "Ana Example Jr."])
def test_a_contacts_title_does_not_keep_the_name(session: Session, contact: str) -> None:
    session.add(Person(full_name=contact))
    session.commit()
    assert "Example" not in without_contacts(session, "Did Ana Example leave?")
