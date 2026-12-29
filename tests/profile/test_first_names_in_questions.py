"""A contact's first name alone in a question (CH-333). Every name here is made up."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Person
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.profile.contact_names import without_contacts


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Is Priya a good referral?", "Is [contact] a good referral?"),
        ("Priya or Tomasz for Acme?", "[contact] or [contact] for Acme?"),
        ("Could Priya refer me?", "Could [contact] refer me?"),
        ("Is Grace a good referral?", "Is [contact] a good referral?"),
        ("Should I ask Harvey about it?", "Should I ask [contact] about it?"),
        ("How is Harvey for new grads?", None),  # Harvey AI is a saved company
        ("Why does Harvey AI rank first?", None),
        ("Is grace period pay normal?", None),
        ("Mark #3 as done", None),
        ("Is Austin cheaper than Boston?", None),
        ("Is May too late to start?", None),
        ("Compare Google with Santa Priya", None),
        ("Is Johnson & Harvey hiring?", None),
        ("Would Priya OK it?", "Would [contact] OK it?"),
        ("Google? Priya said yes", "Google? [contact] said yes"),
        ("I think Priya and Tomasz work there", "I think [contact] and [contact] work there"),
    ],
)
def test_a_contacts_first_name_in_a_question_stays_here(
    session: Session, question: str, expected: str | None
) -> None:
    firsts = "Priya Tomasz Grace Harvey Mark Austin May".split()
    session.add_all([Person(full_name=f"{first} Sample") for first in firsts])
    session.add(Company(name="Harvey AI", name_key="harvey ai"))
    assert without_contacts(session, question) == (expected or question)
