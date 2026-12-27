"""Names stay on the Mac on paths that went round the redaction (CH-319)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import test_pipeline
from sqlalchemy.orm import Session

from careerhub.core.models import Assessment, Job, Person
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.settings import Settings
from careerhub.core.storage import session_factory
from careerhub.llm import Router
from careerhub.llm.fake import FakeProvider
from careerhub.modules.conversation import ask, build_context
from careerhub.modules.jobs.manual import add_job, clean_pasted_again
from careerhub.modules.jobs.scoring import score_job
from careerhub.modules.jobs.tailoring import tailor_job
from careerhub.pipeline import run_nightly
from careerhub.profile.extract import extract_and_save
from careerhub.profile.models import ProfileDoc
from careerhub.profile.redact import personal_text, transcript_text
from careerhub.profile.rubric import Rubric

env = test_pipeline.env
RESUME = """Maya Elise Thornton
maya@example.edu
Acme Labs, Software Intern, 2025. Built a Python parser.
References: Priya Raman, Staff Engineer at Stripe
"""
SETTINGS = Settings.model_validate(
    {
        "providers": [{"name": "local", "kind": "local", "model": "m"}],
        "model_routes": {t: ["local"] for t in ("extract", "score", "tailor", "profile_extract")},
    }
)


@pytest.mark.parametrize("name", ["YOUR NAME", "your name", '""', '"  "'])
@pytest.mark.parametrize("switched_on", [True, False])
def test_nothing_about_you_is_sent_while_your_name_is_not_known(
    env: Any, name: str, switched_on: bool
) -> None:
    engine, data = env
    (data / "inputs" / "resume").mkdir(parents=True)
    (data / "inputs" / "resume" / "resume.txt").write_text(RESUME)
    (data / "profile" / "profile.md").write_text(f"---\nname: {name}\nskills: [Python]\n---\n")
    if not switched_on:
        (data / "profile" / "ready.json").unlink()
    sent: list[str] = []
    good = test_pipeline.handler()

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.decode())
        return good.send(request)

    client = httpx.Client(transport=httpx.MockTransport(handle))
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, client, test_pipeline.NOW)
    assert report.extracted == 1 and any("extract structured facts" in text for text in sent)
    assert not any("Thornton" in text or "Document type:" in text for text in sent)
    assert (report.scored, report.tailored, report.profile_facts) == (0, 0, 0)
    assert any("your own name in profile.md" in line for line in report.problems + report.notes)


@pytest.fixture
def session(env: Any) -> Any:
    with session_factory(env[0])() as session:
        yield session


def _paste(session: Session, text: str) -> Job:
    return add_job(session, "https://example.com/jobs/1", "Stripe", "ML Engineer", text).job


def test_a_contact_in_your_own_words_or_your_resume_is_not_sent(
    session: Session, tmp_path: Path
) -> None:
    session.add(Person(full_name="Priya Raman"))
    job = _paste(session, "Build models.")
    session.add(Assessment(job_id=job.id, filter_passed=True, filter_results={}))
    session.commit()
    doc = ProfileDoc(name="Maya Thornton", about="My friend Priya Raman at Stripe can refer me.")
    criteria = [
        {"name": "Priya Raman's team", "weight": 1, "description": "10 if Priya Raman is there"}
    ]
    rubric = Rubric.model_validate({"version": 1, "criteria": criteria})
    score = {"criteria": [{"name": "[contact]'s team", "score": 8}], "explanation": "Fits."}
    model = FakeProvider(
        "m",
        replies=[
            json.dumps(score),
            json.dumps({"lead_with": ["x"], "gaps": [], "resume_suggestions": []}),
            json.dumps({"skills": ["Python"]}),
            json.dumps({"answer": "Yes."}),
        ],
    )
    router = Router([model])
    scored = score_job(session, router, job, doc, rubric, ["m"])
    assert scored is not None and scored.fit_score == 80
    assert tailor_job(session, router, job, doc, RESUME, ["m"]) is not None
    path = tmp_path / "resume.txt"
    path.write_text(RESUME)
    assert extract_and_save(session, router, "resume", path, doc, ["m"]) is not None
    context = build_context(session, rubric, doc.name, [], None)
    assert ask(session, router, ["m"], "What fits?", context, doc.name, []).ok
    prompts = [request.prompt for request in model.requests]
    assert len(prompts) == 4
    for prompt in prompts:
        assert "Priya" not in prompt and "Raman" not in prompt and "Thornton" not in prompt
        assert "[contact]" in prompt
    assert "Acme Labs, Software Intern, 2025" in prompts[1]


def test_a_pasted_page_is_cleaned_again_when_contacts_arrive_later(session: Session) -> None:
    text = "Build models. Pay $150,000 - $180,000.\nPeople you know: Omar Haddad"
    job = _paste(session, text)
    board = "Omar Haddad founded Acme."
    session.add(
        Job(
            company_id=job.company_id,
            source_id=job.source_id,
            external_id="b",
            dedupe_key="b",
            title="PM",
            url="https://example.com/b",
            raw_text=board,
            raw_payload={"id": 7},
            first_seen_at=job.first_seen_at,
            last_seen_at=job.last_seen_at,
        )
    )
    session.add(Person(full_name="Omar Haddad"))
    session.commit()
    assert clean_pasted_again(session) == 1
    assert job.raw_text == text.replace("Omar Haddad", "[contact]")
    assert session.query(Job).filter_by(external_id="b").one().raw_text == board
    assert clean_pasted_again(session) == 0  # so it is read again only once


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("Maya Elise Thornton\nAcme", "[name]\nAcme"),
        ("MAYA ELISE THORNTON", "[name]"),
        ("Name: Thornton, Maya Elise\nMajor: CS", "Name: [name]\nMajor: CS"),
        ("Thornton, Maya E.", "[name]"),
        ("Thornton, Maya  Harvard College, 2025", "[name] Harvard College, 2025"),
        ("Thornton, Maya     Economics\nGPA 3.8", "[name] Economics\nGPA 3.8"),
        ("Thornton, Maya Economics", "[name] Economics"),
        ("Name: Thornton, Maya Sophomore", "Name: [name] Sophomore"),
        ("Maya Thornton Portfolio Maya Thornton", "[name] Portfolio [name]"),
        ("Maya led a team at Elise Labs", "[name] led a team at Elise Labs"),
    ],
)
def test_a_middle_name_your_profile_lacks_goes_too(text: str, left: str) -> None:
    assert " ".join(personal_text(text, "Maya Thornton").split()) == " ".join(left.split())


def test_a_michigan_username_is_an_id() -> None:
    assert "mthorn" not in transcript_text("Uniqname: mthorn", "Maya Thornton")


def test_a_suggestion_with_a_hidden_word_is_not_offered(session: Session) -> None:
    change = {"key": "locations", "action": "add", "value": "[name], TX"}
    model = FakeProvider("m", replies=[json.dumps({"answer": "Done.", "change": change})])
    answer = ask(session, Router([model]), ["m"], "Add Austin, TX", "", "Austin Reed", [])
    assert answer.ok and answer.proposal_id is None and "Not suggested" in answer.text


def test_criteria_that_differ_only_by_a_contact_can_still_be_scored(session: Session) -> None:
    session.add_all([Person(full_name="Priya Raman"), Person(full_name="Omar Haddad")])
    job = _paste(session, "Build models.")
    session.add(Assessment(job_id=job.id, filter_passed=True, filter_results={}))
    session.commit()
    names = ("Near Priya Raman", "Near Omar Haddad", "field")
    criteria = [{"name": n, "weight": 1, "description": "d"} for n in names]
    rubric = Rubric.model_validate({"version": 1, "criteria": criteria})
    shown = ("Near [contact] 1", "Near [contact] 2", "field")
    reply = {"criteria": [{"name": n, "score": 5} for n in shown], "explanation": "Fits."}
    model = FakeProvider("m", replies=[json.dumps(reply)])
    scored = score_job(session, Router([model]), job, ProfileDoc(name="Maya"), rubric, ["m"])
    assert scored is not None and scored.fit_score == 50
    assert all(name in model.requests[0].prompt for name in shown)


def test_a_typo_in_the_profile_still_lets_the_boards_be_saved(env: Any) -> None:
    engine, data = env
    with session_factory(engine)() as session:
        _paste(session, "Build models.")
    (data / "profile" / "profile.md").write_text("---\nname: Maya\nskills: [Python\n---\n")
    client = test_pipeline.handler()
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, client, test_pipeline.NOW)
    assert (report.sources_ok, report.new_jobs) == (1, 2)
    assert any("profile.md" in problem for problem in report.problems)
