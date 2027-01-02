"""What leaves this Mac: recruiters, pasted titles, IDs, and whole nights (CH-374). Made-up data."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
import test_pipeline
from sqlalchemy import text as sql

from careerhub.core.logging import configure_logging
from careerhub.core.models import Assessment, Person
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.settings import Settings
from careerhub.core.storage import session_factory
from careerhub.llm import Router
from careerhub.llm.fake import FakeProvider
from careerhub.llm.provider import Destination
from careerhub.modules.conversation import ask, build_context
from careerhub.modules.jobs.extract import extract_and_save
from careerhub.modules.jobs.manual import add_job, clean_pasted_again
from careerhub.modules.jobs.rank_evals import LabeledPosting, run_ranking_eval
from careerhub.pipeline import run_nightly
from careerhub.profile.models import HardConstraints, ProfileDoc
from careerhub.profile.redact import personal_text, redact_own_numbers, redact_public_contacts
from careerhub.profile.rubric import Rubric

env = test_pipeline.env


def trainer() -> FakeProvider:
    """A free cloud model that trains on what it reads."""
    return FakeProvider("free", Destination.CLOUD, True, [test_pipeline.EXTRACT])


@pytest.fixture
def session(env: Any) -> Any:
    with session_factory(env[0])() as session:
        yield session


def nightly(
    env: Any, monkeypatch: pytest.MonkeyPatch, content: str | None = None
) -> dict[str, str]:
    """Run a whole night: extraction on a free training model, the rest on a local one."""
    if content:
        job = {**test_pipeline.BOARD["jobs"][0], "content": content}
        monkeypatch.setattr(test_pipeline, "BOARD", {"jobs": [job]})
    settings = Settings.model_validate(
        {
            "providers": [
                {"name": "free", "kind": "google", "model": "g", "trains_on_data": True,
                 "input_per_mtok": 0, "output_per_mtok": 0},
                {"name": "local", "kind": "local", "model": "m"},
            ],
            "model_routes": {
                "extract": ["free"], "score": ["local"], "tailor": ["local"],
                "profile_extract": ["local"],
            },
        }
    )  # fmt: skip
    good, sent = test_pipeline.handler(), {"free": "", "local": ""}

    def handle(request: httpx.Request) -> httpx.Response:
        if "googleapis" in request.url.host:
            sent["free"] += json.loads(request.content)["contents"][0]["parts"][0]["text"]
            parts = [{"text": test_pipeline.EXTRACT}]
            return httpx.Response(200, json={"candidates": [{"content": {"parts": parts}}]})
        if request.url.host == "localhost":
            sent["local"] += json.loads(request.content)["messages"][-1]["content"]
        return good.send(request)

    store = InMemoryKeyStore()
    monkeypatch.setattr("careerhub.llm.setup.load_api_key", lambda store, name: "k")
    client = httpx.Client(transport=httpx.MockTransport(handle))
    report = run_nightly(env[0], store, settings, client, test_pipeline.NOW)
    sent["report"] = report.summary()
    return sent


def test_a_recruiter_in_a_board_posting_is_not_sent_to_a_model_that_trains(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PRD, privacy tiers: recruiter names in public postings count as Personal."""
    sent = nightly(
        env, monkeypatch,
        "Build ML systems. Questions? Contact our recruiter Dana Whitfield, "
        "dana.whitfield@acme.example, (617) 555-0142.",
    )  # fmt: skip
    assert "Build ML systems" in sent["free"]
    found = [w for w in ("Whitfield", "dana.whitfield@", "555-0142") if w in sent["free"]]
    assert found == []


def test_a_pasted_jobs_title_is_cleaned_like_its_text(session: Any) -> None:
    session.add(Person(full_name="Priya Raman"))
    session.commit()
    job = add_job(
        session, "https://example.com/jobs/1", "Stripe",
        "ML Engineer (Priya Raman's team, priya@stripe.example) - Jane Sample",
        "Build models with Priya Raman.",
    ).job  # fmt: skip
    model = trainer()
    extract_and_save(session, Router([model]), job, ["free"])
    prompt = model.requests[0].prompt
    assert "Build models with [contact]" in prompt
    assert [w for w in ("Raman", "priya@", "Sample") if w in prompt] == []


def test_a_labeled_title_is_cleaned_in_the_ranking_eval(session: Any) -> None:
    session.add(Person(full_name="Priya Raman"))
    session.commit()
    case = LabeledPosting.model_validate(
        {"id": "a", "company": "Stripe", "title": "ML Engineer, Priya Raman's team",
         "location": "Boston, MA", "label": "great", "reason": "r", "text": "Build models."}
    )  # fmt: skip
    model = trainer()
    rubric = Rubric.model_validate(
        {"version": 1, "criteria": [{"name": "field", "weight": 1, "description": "d"}]}
    )
    scorer = FakeProvider("s", replies=[test_pipeline.SCORE])
    run_ranking_eval(
        session, Router([model, scorer]), [case], ProfileDoc(name="Jane Sample"), rubric,
        HardConstraints(), ["free"], ["s"],
    )  # fmt: skip
    assert "Raman" not in model.requests[0].prompt


@pytest.mark.parametrize("line", ["Student ID: 90012345", "Passport No: X1234567"])
def test_an_id_on_a_resume_is_removed(env: Any, monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    folder = env[1] / "inputs" / "resume"
    folder.mkdir(parents=True)
    (folder / "resume.txt").write_text(f"Jane Sample\n{line}\nAcme Labs intern 2025\n")
    sent = nightly(env, monkeypatch)["local"]
    assert sent.count("Acme Labs intern") == 2  # the facts and the tailoring notes
    assert line.split(": ")[1] not in sent


def test_nothing_private_in_logs_cache_cost_or_summary(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, data = env
    for kind in ("resume", "transcript"):
        (data / "inputs" / kind).mkdir(parents=True)
    (data / "inputs/resume/r.txt").write_text(
        "Jane Sample\njane@example.edu (734) 555-0142\n12 Elm Street, Boston, MA 02110\n"
        "Acme Labs intern\nReferences: Priya Raman\n"
    )
    (data / "inputs/transcript/t.txt").write_text(
        "Sample, Jane  Student ID: 90012345  DOB: 03/12/2004\nCS 101 Intro A 4.0\n"
    )
    with session_factory(engine)() as s:
        s.add(Person(full_name="Priya Raman", email="priya@x.example", notes="met at a secretfair"))
        s.commit()
    log = data / "logs" / "careerhub.log"
    configure_logging("DEBUG", log)
    try:
        sent = nightly(env, monkeypatch)
    finally:
        for h in list(logging.getLogger("careerhub").handlers):
            logging.getLogger("careerhub").removeHandler(h)
            h.close()
    private = ("Sample", "jane@", "555-0142", "Elm Street", "90012345", "03/12/2004", "Raman",
               "priya@", "secretfair")  # fmt: skip
    with session_factory(engine)() as s:
        tables = "".join(
            str(s.execute(sql(f"select * from {t}")).all())
            for t in ("llm_cache", "llm_usage", "run_log")
        )
    for where in (sent["free"], sent["local"], sent["report"], log.read_text(), tables):
        assert [w for w in private if w in where] == []
    assert "Acme Labs intern" in sent["local"] and "CS 101 Intro A 4.0" in sent["local"]


def test_personal_text_keeps_an_ordinary_resume() -> None:
    text = (
        "B.S.E. in Computer Science, GPA: 3.87/4.00, Aug 2023 - May 2027\n"
        "Amazon Web Services, Seattle, WA 05/2026 - 08/2026\n"
        "- p99 latency 1200 ms to 350 ms over 10,000,000 requests; sizes 256, 512, 1024, 2048\n"
        "ASP.NET, Node.js, Socket.io, C++17; arXiv 2401.01234; $12,500; rank 23 of 2,345"
    )
    assert personal_text(text, "Jane Sample") == text


def test_a_pasted_page_loses_your_birth_date_and_id(session: Any) -> None:
    job = add_job(
        session, "https://example.com/jobs/2", "Stripe", "ML Engineer",
        "Build models.\nYour application: Jane Sample, Date of birth: 03/12/2004, "
        "Student ID: 90012345",
    ).job  # fmt: skip
    model = trainer()
    extract_and_save(session, Router([model]), job, ["free"])
    prompt = model.requests[0].prompt
    assert "Build models" in prompt and "Jane Sample" not in prompt
    assert [w for w in ("03/12/2004", "90012345") if w in prompt] == []


def test_a_question_and_its_context_are_clean_and_readable(session: Any) -> None:
    session.add(Person(full_name="Priya Raman", email="priya@x.example", notes="secretfair"))
    job = add_job(session, "https://example.com/3", "Booking.com", "ML Engineer", "Models.").job
    why = "Priya Raman is at Booking.com; ResNet-50, 3.87 GPA, Boston, MA fit Jane Sample."
    session.add(
        Assessment(job_id=job.id, filter_passed=True, filter_results={}, fit_score=80,
                   explanation=why)
    )  # fmt: skip
    session.commit()
    model = FakeProvider("m", replies=['{"answer": "Yes."}'])
    context = build_context(session, None, "Jane Sample", [], None)
    asked = "Should Priya Raman (priya@x.example) refer me, Jane, to Booking.com? 734-555-0142"
    assert ask(session, Router([model]), ["m"], asked, context, "Jane Sample", []).ok
    prompt = model.requests[0].prompt
    private = ("Priya", "Raman", "priya@", "Jane", "Sample", "555-0142", "secretfair")
    assert [w for w in private if w in prompt] == []
    assert "Booking.com; ResNet-50, 3.87 GPA, Boston, MA fit" in prompt


@pytest.mark.parametrize(
    "text",
    [
        "Contact Dana Whitfield at dana@acme.example.",
        "Recruiter: Dana R. Whitfield (dana@acme.example)",
        "Questions? Email Dana Whitfield, (617) 555-0142",
        "Reach out to our hiring manager, Dana Whitfield: linkedin.com/in/danawhitfield",
    ],
)
def test_a_name_beside_an_address_goes_with_it(text: str) -> None:
    cleaned = redact_public_contacts(text)
    assert "Dana" not in cleaned and "Whitfield" not in cleaned.replace("dana@", "")


@pytest.mark.parametrize(
    "text",
    [
        "Pay: $85,000 - $95,000. Apply by January 15, 2027 or 2027-01-15. Requisition 1234567.",
        "You will contact Acme Robotics customers and email New York teams about PyTorch.",
        "Graduating between December 2026 and June 2027. 3.0 GPA. 401(k), ISO 9001, 5-7 years.",
    ],
)
def test_an_ordinary_posting_stays_whole(text: str) -> None:
    assert redact_public_contacts(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "Built Face ID 2 for 1200 users; student number 1 in a class of 3400",
        "National number 1 team 2024. Employee number forecasts for 2025",
        "Visa: payments team, 2025. Passport app, 12000 downloads",
    ],
)
def test_numbers_that_are_no_id_stay(text: str) -> None:
    assert redact_own_numbers(text) == text


def test_a_job_with_a_name_in_its_title_is_added_once(session: Any) -> None:
    session.add(Person(full_name="Priya Raman"))
    session.commit()
    given = ("https://example.com/jobs/4", "Stripe", "Engineer, Priya Raman's team", "Models.")
    first, again = add_job(session, *given), add_job(session, *given)
    assert first.job.id == again.job.id and "Raman" not in first.job.title


def test_a_title_is_cleaned_when_the_contact_is_added_later(session: Any) -> None:
    given = ("https://example.com/jobs/5", "Stripe", "Engineer, Priya Raman's team", "Models.")
    job = add_job(session, *given).job
    session.add(Person(full_name="Priya Raman"))
    session.commit()
    assert clean_pasted_again(session) == 1 and "Raman" not in job.title
    assert clean_pasted_again(session) == 0
