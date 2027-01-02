"""What a model writes, and what the user then reads (CH-367). Made-up data, no network."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import (
    Assessment,
    Company,
    Feedback,
    Job,
    Proposal,
    Source,
)
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import Router
from careerhub.llm.cache import ResponseCache
from careerhub.llm.fake import FakeProvider
from careerhub.modules.conversation import ask
from careerhub.modules.jobs.scoring import score_job
from careerhub.modules.jobs.tailoring import build_request, notes_are_old, tailor_job
from careerhub.modules.jobs.todo import jobs_to_prepare
from careerhub.profile.extract import extract_and_save
from careerhub.profile.inputs import find_resume
from careerhub.profile.models import ProfileDoc
from careerhub.profile.rubric import starter_rubric, write_starter_rubric
from careerhub.web.app import create_app
from careerhub.web.plain import first_sentence, plain

NOW = datetime(2027, 1, 1, 15, tzinfo=UTC)
DOC = ProfileDoc(name="Robin Sample", skills=["Python"], interests=["robotics"])


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile" / "profile.md").write_text("---\nname: Robin Sample\n---\n")
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    with session_factory(engine)() as opened:
        yield opened


def make_job(session: Session, n: int = 1, score: float | None = 80.0, text: str = "Hi.") -> Job:
    source = session.query(Source).first() or Source(
        kind="greenhouse", name="s", url="u", status="approved"
    )
    firm = session.query(Company).first() or Company(name="Acme", name_key="acme")
    session.add_all([source, firm])
    session.flush()
    job = Job(
        company=firm, source_id=source.id, external_id=str(n), title=f"Engineer {n}",
        url=f"https://x.com/{n}", location="Boston, MA", dedupe_key=f"k{n}", first_seen_at=NOW,
        last_seen_at=NOW, raw_text=text, structured_fields={"fields": {"level": "entry"}},
    )  # fmt: skip
    session.add(job)
    session.flush()
    session.add(Assessment(job_id=job.id, filter_passed=True, fit_score=score, explanation="Ok."))
    session.commit()
    return job


def page(session: Session, path: str) -> str:
    app = create_app("t", 8765, lambda: True, session_factory(session.get_bind()))
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    client.get("/?t=t")
    reply = client.get(path)
    assert reply.status_code == 200
    return reply.text


def score_reply(explanation: str, name: str = "{}") -> str:
    criteria = [
        {"name": name.format(c.name), "score": 8, "reason": "It fits."}
        for c in starter_rubric().criteria
    ]
    return json.dumps({"criteria": criteria, "explanation": explanation})


def chat(session: Session, question: str, answer: dict[str, Any]) -> Any:
    model = FakeProvider("m", replies=[json.dumps(answer)])
    return ask(session, Router([model]), ["m"], question, "ctx", "Robin Sample", [])


@pytest.mark.parametrize(
    ("text", "first"),
    [
        (
            "Your B.S. in Physics matches the optics work. It is in Boston.",
            "Your B.S. in Physics matches the optics work.",
        ),
        (
            "It is open to U.S. citizens and new grads. Pay is fine.",
            "It is open to U.S. citizens and new grads.",
        ),
        (
            "Acme Inc. builds robots, which you like. Pay is fine.",
            "Acme Inc. builds robots, which you like.",
        ),
    ],
)
def test_the_reason_on_a_card_is_a_whole_sentence(text: str, first: str) -> None:
    assert first_sentence(text) == first


def test_markdown_in_an_explanation_is_not_shown_raw(session: Session) -> None:
    job = make_job(session, score=None)
    model = FakeProvider("m", replies=[score_reply("**Strong match:** the *field* fits you well.")])
    assert score_job(session, Router([model]), job, DOC, starter_rubric(), ["m"])
    assert "**" not in page(session, f"/jobs/{job.id}")


def test_markdown_in_tailoring_notes_is_not_shown_raw(session: Session) -> None:
    job = make_job(session)
    notes = {"lead_with": ["**Robot arm project** - it shows controls work"], "gaps": ["`ROS`"]}
    model = FakeProvider("m", replies=[json.dumps(notes)])
    assert tailor_job(session, Router([model]), job, DOC, "Built a robot arm.", ["m"])
    shown = page(session, f"/jobs/{job.id}")
    assert "**" not in shown and "`ROS`" not in shown


def test_markdown_in_an_answer_is_not_shown_raw(session: Session) -> None:
    assert chat(session, "why?", {"answer": "Two reasons:\n\n- **Field**: robotics"}).ok
    assert "**" not in page(session, "/conversation")


def test_a_criterion_is_shown_under_the_name_in_the_rubric(session: Session) -> None:
    job = make_job(session, score=None)
    model = FakeProvider("m", replies=[score_reply("It fits.", "**{}** (weight 2)")])
    done = score_job(session, Router([model]), job, DOC, starter_rubric(), ["m"])
    assert done is not None
    assert [c["name"] for c in done.criteria_scores] == [c.name for c in starter_rubric().criteria]


def test_asking_again_after_an_unreadable_suggestion_asks_the_model(session: Session) -> None:
    """The page says "could not be read. Ask again", and the saved bad answer came back."""
    bad = {"key": "remote_ok", "action": "set", "value": "off"}
    good = {**bad, "value": False}
    model = FakeProvider(
        "m", replies=[json.dumps({"answer": "Remote off.", "change": c}) for c in (bad, good)]
    )  # fmt: skip
    router = Router([model], cache=ResponseCache(session_factory(session.get_bind())))
    ask(session, router, ["m"], "No remote jobs", "ctx", "Robin Sample", [])
    again = ask(session, router, ["m"], "No remote jobs", "ctx", "Robin Sample", [])
    assert len(model.requests) > 1
    assert again.proposal_id is not None


@pytest.mark.parametrize(
    "extra",
    [
        {"change": {"key": "excluded_companies", "action": "add", "value": "Acme", "reason": "x"}},
        {"rubric": {"action": "reweigh", "name": "pay", "weight": 5, "description": ""}},
    ],
)
def test_an_extra_or_blank_key_does_not_lose_the_suggestion(
    session: Session, extra: dict[str, Any]
) -> None:
    write_starter_rubric()
    assert chat(session, "do it", {"answer": "Suggested below.", **extra}).proposal_id is not None


@pytest.mark.parametrize("name", ["pay (weight 2)", "**pay**", "company_stage"])
def test_a_rubric_change_finds_the_criterion_scoring_would(session: Session, name: str) -> None:
    write_starter_rubric()
    change = {"action": "reweigh", "name": name, "weight": 5}
    assert chat(session, "pay counts more", {"answer": "Ok.", "rubric": change}).proposal_id


def test_a_second_suggestion_is_not_dropped_without_a_word(session: Session) -> None:
    write_starter_rubric()
    result = chat(
        session,
        "No remote jobs, and pay should count more",
        {
            "answer": "I suggested both changes below.",
            "change": {"key": "remote_ok", "action": "set", "value": False},
            "rubric": {"action": "reweigh", "name": "pay", "weight": 5},
        },
    )
    assert session.query(Proposal).count() == 2 or "Not suggested" in result.text


def test_tailoring_reads_the_end_of_a_long_posting(session: Session) -> None:
    """Scoring keeps the end (CH-345); the notes never saw the requirements there."""
    about = "We are a friendly company with many offices. " * 150
    job = make_job(session, text=f"{about}\nRequirements: experience with ROS and Gazebo.")
    assert "ROS and Gazebo" in build_request(job, DOC, "resume").prompt


def test_notes_from_an_earlier_resume_say_so(session: Session, tmp_path: Path) -> None:
    """Notes are renewed for a few jobs only; on the others the old ones looked current."""
    folder = tmp_path / "inputs" / "resume"
    folder.mkdir(parents=True)
    (folder / "resume.txt").write_text("Barista. Built a robot arm.")
    jobs = [make_job(session, n, score=90 - n) for n in range(1, 8)]
    last = jobs[-1]
    notes = json.dumps({"resume_suggestions": ["Cut the barista job"]})
    tailor_job(
        session, Router([FakeProvider("m", replies=[notes])]), last, DOC,
        "Barista. Built a robot arm.", ["m"],
    )  # fmt: skip
    session.add_all([Feedback(job_id=j.id, reaction="interested") for j in jobs])
    session.commit()
    assert last.id not in {job.id for job, _ in jobs_to_prepare(session, 5)}  # never renewed

    def section() -> str:
        found = re.search(r'id="tailor-h".*?</section>', page(session, f"/jobs/{last.id}"), re.S)
        assert found
        return found.group(0)

    before = section()
    (folder / "resume.txt").write_text("Built a robot arm. Led the robotics club.")
    after = section()
    assert "Cut the barista job" not in after or after != before


def test_a_transcript_with_codes_only_is_read(session: Session, tmp_path: Path) -> None:
    """The prompt says null for what isn't stated; the reader then refused the whole answer."""
    path = tmp_path / "transcript.txt"
    path.write_text("Fall 2025\nPHYS 201 A\nCS 101 A-\nGPA 3.8")
    answer = {
        "experiences": [], "education": [], "gpa": 3.8, "skills": [], "projects": [], "awards": [],
        "courses": [
            {"code": "PHYS 201", "title": None, "grade": "A", "term": "Fall 2025"},
            {"code": "CS 101", "title": None, "grade": "A-", "term": "Fall 2025"},
        ],
    }  # fmt: skip
    model = FakeProvider("m", replies=["```json\n" + json.dumps(answer) + "\n```"])
    assert extract_and_save(session, Router([model]), "transcript", path, DOC, ["m"]) is not None


def test_an_activity_without_a_role_is_not_lost(session: Session, tmp_path: Path) -> None:
    path = tmp_path / "resume.txt"
    path.write_text("Tutor, City Library\nRed Cross, 2024 to 2025\n- Ran blood drives")
    jobs = [
        {"role": "Tutor", "organization": "City Library", "points": []},
        {"role": None, "organization": "Red Cross", "points": ["Ran blood drives"]},
    ]
    model = FakeProvider("m", replies=[json.dumps({"experiences": jobs})])
    row = extract_and_save(session, Router([model]), "resume", path, DOC, ["m"])
    assert row is not None and "Red Cross" in json.dumps(row.facts)


@pytest.mark.parametrize("text", ["C* and D* search", "a snake_case_name", "5 * 3 * 2", "2 ** 3"])
def test_what_is_no_markdown_stays(text: str) -> None:
    assert plain(text) == text


def test_a_reweigh_that_also_rewords_is_still_refused(session: Session) -> None:
    write_starter_rubric()
    change = {"action": "reweigh", "name": "pay", "weight": 5, "description": "New words"}
    assert chat(session, "do it", {"answer": "Ok.", "rubric": change}).proposal_id is None


def test_one_suggestion_says_nothing_about_a_second(session: Session) -> None:
    change = {"key": "remote_ok", "action": "set", "value": False}
    result = chat(session, "no remote", {"answer": "Ok.", "change": change, "rubric": None})
    assert result.proposal_id and "Not suggested" not in result.text


def test_a_resume_that_says_the_same_is_not_an_earlier_version(
    session: Session, tmp_path: Path
) -> None:
    main = tmp_path / "inputs" / "resume" / "main.tex"
    main.parent.mkdir(parents=True)
    body = "\\begin{document}Python at Globex%s\n\\end{document}\n"
    main.write_text(body % "", encoding="utf-8")
    job = make_job(session)
    reply = json.dumps({"lead_with": ["Python"], "gaps": [], "resume_suggestions": []})
    router = Router([FakeProvider("m", replies=[reply, reply])])
    doc = ProfileDoc(name="Robin Sample")

    def night() -> bool:
        resume, _ = find_resume()
        assert resume is not None
        return tailor_job(session, router, job, doc, resume.read().text, ["m"]) is not None

    assert night()
    main.write_text(body % " % margins are fine now", encoding="utf-8")
    assert not night()  # the same words: the notes are up to date, and never renewed
    assessment = session.scalars(select(Assessment)).one()
    assert not notes_are_old(assessment)
