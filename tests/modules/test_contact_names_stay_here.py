"""Names that must not reach a model through a question or a pasted page. All made up."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Person
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import Router
from careerhub.llm.fake import FakeProvider
from careerhub.modules.conversation import ask
from careerhub.modules.jobs.extract import build_request
from careerhub.modules.jobs.manual import add_job


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile" / "profile.md").write_text(
        "---\nname: Jane Q Sample\naliases: [Janie]\n---\n", encoding="utf-8"
    )
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def test_a_contact_named_in_a_question_stays_here(session: Session) -> None:
    session.add(Person(full_name="José Contreras-Vega, PhD"))
    session.commit()
    fake = FakeProvider("m", replies=['{"answer": "ok"}'])
    question = "Jose Contreras Vega was laid off at Acme. Is #1 still a fit? Does Vega matter?"
    assert ask(session, Router([fake]), ["m"], question, "none", "Jane Sample", []).ok
    prompt = fake.requests[0].prompt
    assert "Contreras" not in prompt
    assert "[contact] was laid off at Acme. Is #1 still a fit? Does Vega matter?" in prompt


@pytest.mark.parametrize("shown", ["Jane Sample", "Jane Q Sample", "Janie Sample"])
def test_your_name_on_a_pasted_page_is_not_sent_as_public_text(
    session: Session, shown: str
) -> None:
    page = f"{shown}\nView profile\nML Engineer at Acme. Sample data pipelines."
    url = "https://www.linkedin.com/jobs/view/3912345678"
    job = add_job(session, url, "Acme", "ML Engineer", page).job
    prompt = build_request(job, "Acme").prompt
    assert shown not in prompt
    assert "[name]\nView profile\nML Engineer at Acme. Sample data pipelines." in prompt
