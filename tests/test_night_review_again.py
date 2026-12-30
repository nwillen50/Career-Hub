"""What a second review of CH-333 found. Invented people and jobs only."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Application, Company, Job, Person, Source, utcnow
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import LLMRequest, LLMResponse, Router
from careerhub.llm.provider import Destination
from careerhub.modules.conversation import ask
from careerhub.modules.jobs.applications import set_follow_up, set_next_step, track
from careerhub.profile.contact_names import without_contacts


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data" / "profile").mkdir(parents=True)
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


@pytest.mark.parametrize(
    "question",
    [
        "Which jobs are in San Francisco?",
        "Are there jobs in San Jose?",
        "Why is the San Diego job first?",
        "Is St. Louis too far?",
        "Should I apply to JP Morgan?",
        "Is Booz Allen a good fit?",
    ],
)
def test_a_city_or_employer_with_a_contacts_first_name_stays(
    session: Session, question: str
) -> None:
    firsts = "Francisco Jose Diego Louis Morgan Allen".split()
    session.add_all([Person(full_name=f"{first} Sample") for first in firsts])
    session.add(Company(name="JPMorgan Chase", name_key="jpmorgan chase"))
    assert without_contacts(session, question) == question


class Echo:
    """A model that suggests the place it was asked to add, as it read it."""

    name = model = "m"
    trains_on_data = False
    destination = Destination.LOCAL

    def complete(self, request: LLMRequest) -> LLMResponse:
        asked = request.prompt.split("=== QUESTION START ===")[1].split("=== QUESTION END")[0]
        place = asked.split("Add ")[1].split(" to my")[0]
        change = f'{{"key": "locations", "action": "add", "value": "{place}"}}'
        text = f'{{"answer": "ok", "change": {change}, "source": null, "rubric": null}}'
        return LLMResponse(text=text, provider="m", model="m")


def test_san_francisco_can_be_added_to_the_locations(session: Session) -> None:
    session.add(Person(full_name="Francisco Sample"))
    session.commit()
    answer = ask(
        session, Router([Echo()]), ["m"], "Add San Francisco to my locations", "", "Jo Test", []
    )
    assert answer.proposal_id is not None, answer.text


@pytest.mark.parametrize(
    "question", ["How is Grace doing?", "Who is Grace?", "Should I ask about Grace?"]
)
def test_grace_after_is_and_about(session: Session, question: str) -> None:
    session.add(Person(full_name="Grace Sample"))
    assert "Grace" not in without_contacts(session, question)


@pytest.mark.parametrize("edit", ["next_step", "follow_up"])
def test_an_edit_does_not_lose_the_day_you_applied(session: Session, edit: str) -> None:
    source = Source(kind="lever", name="A", url="https://a.example", status="approved")
    company = Company(name="Acme", name_key="acme")
    session.add_all([source, company])
    session.flush()
    job = Job(company=company, source_id=source.id, external_id="1", title="T", dedupe_key="1",
              url="https://a.example/1", first_seen_at=utcnow(), last_seen_at=utcnow())  # fmt: skip
    session.add(job)
    session.commit()
    now = utcnow()

    def on(when: datetime, status: str) -> Application:
        entry = track(session, job.id, status, when)
        session.execute(update(Application).values(updated_at=when))
        session.commit()
        session.refresh(entry)
        return entry

    applied = now - timedelta(days=20)
    on(applied, "applied")  # really applied
    entry = on(now - timedelta(days=2), "interested")  # a slip in the menu, not noticed
    if edit == "next_step":
        set_next_step(session, entry.id, "prepare for the call")
    else:
        set_follow_up(session, entry.id, now + timedelta(days=3))
    entry = track(session, job.id, "interviewing", now)  # corrected
    assert entry.applied_at == applied
