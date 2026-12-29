"""What real resumes, transcripts and contact lists still let through (CH-342). All made up."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import test_pipeline
from sqlalchemy.orm import Session

from careerhub.core.models import Person
from careerhub.core.people import first_name_first
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.settings import Settings
from careerhub.core.storage import session_factory
from careerhub.llm import Router
from careerhub.llm.fake import FakeProvider
from careerhub.modules.conversation import ask
from careerhub.pipeline import run_nightly
from careerhub.profile.redact import personal_text, transcript_text

env = test_pipeline.env
NAME = "Maya Lindgren"
SETTINGS = Settings.model_validate(
    {
        "providers": [{"name": "local", "kind": "local", "model": "m"}],
        "model_routes": {t: ["local"] for t in ("extract", "score", "tailor", "profile_extract")},
    }
)


def _nightly(env: Any, resume: str = "", transcript: Any = None) -> str:
    """Run a night with this LaTeX resume or Word transcript; return the document prompts sent."""
    engine, data = env
    (data / "profile" / "profile.md").write_text(f"---\nname: {NAME}\nskills: [Python]\n---\n")
    if resume:
        (data / "inputs" / "resume").mkdir(parents=True)
        (data / "inputs" / "resume" / "resume.tex").write_text(resume)
    if transcript is not None:
        (data / "inputs" / "transcript").mkdir(parents=True)
        transcript.save(data / "inputs" / "transcript" / "transcript.docx")
    sent: list[str] = []
    good = test_pipeline.handler()

    def handle(request: httpx.Request) -> httpx.Response:
        if b"messages" in request.content:
            sent.append(json.loads(request.content)["messages"][-1]["content"])
        return good.send(request)

    client = httpx.Client(transport=httpx.MockTransport(handle))
    run_nightly(engine, InMemoryKeyStore(), SETTINGS, client, test_pipeline.NOW)
    seen = [text for text in sent if "Document type:" in text or "tailor their job" in text]
    assert seen
    return "\n".join(text.replace("Job: ", "") for text in seen)


AWESOME_CV = r"""\documentclass{awesome-cv}
\name{Maya}{Lindgren}
\mobile{(+1) 617-555-0142}
\dateofbirth{March 14th, 2004}
\github{%s}
\linkedin{%s}
\begin{document}
\cventry{Intern}{Acme}{Boston, MA}{Jun. 2025}{Built a parser}
\end{document}"""


def test_a_birth_date_in_a_latex_template_is_not_sent(env: Any) -> None:
    assert "2004" not in _nightly(env, AWESOME_CV % ("mlindgren", "mlindgren"))


def test_a_birth_date_in_moderncv_is_not_sent(env: Any) -> None:
    resume = "\\name{Maya}{Lindgren}\n\\born{14 March 2004}\n\\begin{document}\nIntern, Acme\n"
    assert "2004" not in _nightly(env, resume)


@pytest.mark.parametrize("handle", ["mlindgren", "codingowl"])
def test_usernames_in_a_latex_template_are_not_sent(env: Any, handle: str) -> None:
    assert handle not in _nightly(env, AWESOME_CV % (handle, handle))


def _word(rows: list[tuple[str, ...]]) -> Any:
    import docx

    document = docx.Document()
    table = document.add_table(rows=0, cols=len(rows[0]))
    for row in rows:
        for cell, text in zip(table.add_row().cells, row, strict=True):
            cell.text = text
    document.add_paragraph("CS 101 Intro A")
    return document


def test_a_short_student_id_in_a_word_table_is_not_sent(env: Any) -> None:
    sent = _nightly(env, transcript=_word([("Name", NAME), ("Student ID", "123456")]))
    assert "123456" not in sent and "CS 101 Intro A" in sent


def test_a_birth_date_and_id_under_their_headings_are_not_sent(env: Any) -> None:
    rows = [
        ("Name", "Student ID", "Date of Birth", "Major"),
        ("Lindgren, Maya", "123456", "03/14/2004", "CS"),
    ]
    sent = _nightly(env, transcript=_word(rows))
    assert "03/14/2004" not in sent and "123456" not in sent


@pytest.mark.parametrize("line", ["Birth Date: 14-MAR", "Date of Birth: 14-Mar", "DOB: Mar-14"])
def test_a_birth_date_without_its_year_goes_with_a_dash_too(line: str) -> None:
    cleaned = transcript_text(f"{line}\nCS 101 A", NAME)
    assert "14" not in cleaned and "CS 101 A" in cleaned


@pytest.mark.parametrize(
    "text",
    [
        "GPA: 3.87\nExperience\nJane Street, Software Intern",
        "GPA: 3.87/4.00\nWork Experience\nJane Street\nIntern",
        "SAT 1560\nHonors\nState Street Scholar",
        "Summer 2025 Jane Street, Intern",
    ],
)
def test_a_number_and_an_employer_on_another_line_are_no_address(text: str) -> None:
    assert personal_text(text, NAME) == text


@pytest.fixture
def session(env: Any) -> Any:
    with session_factory(env[0])() as session:
        yield session


def _asked(session: Session, contact: str, question: str) -> str:
    session.add(Person(full_name=first_name_first(contact)))  # as the alumni import saves it
    session.commit()
    model = FakeProvider("m", replies=[json.dumps({"answer": "ok"})])
    assert ask(session, Router([model]), ["m"], question, "none", NAME, []).ok
    prompt = model.requests[0].prompt
    return prompt.split("QUESTION START ===\n")[1].split("\n=== QUESTION END")[0]


@pytest.mark.parametrize("said", ["Miguel Garcia Lopez", "Miguel Garcia", "Garcia Lopez, Miguel"])
def test_a_contact_with_two_last_names_listed_last_name_first(session: Session, said: str) -> None:
    left = _asked(session, "Garcia Lopez, Miguel", f"Could {said} refer me?")
    assert not any(part in left for part in ("Miguel", "Garcia", "Lopez"))


@pytest.mark.parametrize(
    ("contact", "question"),
    [
        ("Grace Kim", "Should I reach out to Grace?"),
        ("Grace Kim", "I talked to Grace yesterday. Is #1 her team?"),
        ("Bo Zhang", "Should I email Bo about #1?"),
        ("Lee, Di", "Should I ask Di for a referral?"),
    ],
)
def test_a_first_name_goes_where_you_speak_to_the_person(
    session: Session, contact: str, question: str
) -> None:
    first = first_name_first(contact).split()[0]
    assert f" {first}" not in _asked(session, contact, question)


@pytest.mark.parametrize(
    "question", ["Is the Jan 15 deadline still open?", "Which jobs start in Jan 2027?"]
)
def test_a_contact_called_jan_does_not_remove_the_month(session: Session, question: str) -> None:
    assert _asked(session, "Jan Kowalski", question) == question


def test_two_contacts_joined_by_an_ampersand_go(session: Session) -> None:
    session.add(Person(full_name="Tomasz Reed"))
    left = _asked(session, "Priya Raman", "Do Priya & Tomasz work on the same team?")
    assert "Priya" not in left and "Tomasz" not in left


def test_a_birth_date_under_its_heading_in_a_pdf_is_not_sent() -> None:
    text = "Name Student ID Date of Birth\nLindgren Maya 12345678 14-MAR-2004\nCS 101 Intro A\n"
    cleaned = transcript_text(text, NAME)
    assert "MAR" not in cleaned and "CS 101 Intro A" in cleaned


def test_two_companies_with_an_ampersand_stay(session: Session) -> None:
    question = "Is Johnson & Johnson hiring?"
    assert _asked(session, "Johnson Reed", question) == question


@pytest.mark.parametrize(
    "address", ["12 Maple Street", "48 Grace Hill Road Apt 3", "7 Jane Street"]
)
def test_a_home_address_still_goes(address: str) -> None:
    assert personal_text(f"Lives at {address}", NAME) == "Lives at [address]"
