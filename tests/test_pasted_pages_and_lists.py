"""Pasted pages, usernames, and lists that look like names or addresses (CH-348). Made-up data."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import test_pipeline
from sqlalchemy.orm import Session
from test_names_stay_here import SCORE, SETTINGS, _paste, _rubric

from careerhub.core.models import Assessment, Person, ProfileExtraction
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.storage import session_factory
from careerhub.llm import Router
from careerhub.llm.fake import FakeProvider
from careerhub.modules.jobs.extract import extract_and_save as read_posting
from careerhub.modules.jobs.scoring import score_job
from careerhub.pipeline import run_nightly
from careerhub.profile.extract import ProfileFacts, extract_and_save
from careerhub.profile.models import Preferences, ProfileDoc
from careerhub.profile.redact import (
    redact_profile_links,
    remove_first_and_last,
    remove_usernames,
    transcript_text,
)

env = test_pipeline.env


@pytest.fixture
def session(env: Any) -> Any:
    with session_factory(env[0])() as session:
        yield session


def _score_prompt(
    session: Session, doc: ProfileDoc, preferences: Preferences | None = None, text: str = "Build."
) -> str:
    """Score one job with a fake model and return what the model was sent."""
    job = _paste(session, text)
    session.add(Assessment(job_id=job.id, filter_passed=True, filter_results={}))
    session.commit()
    model = FakeProvider("m", replies=[SCORE])
    assert score_job(session, Router([model]), job, doc, _rubric("d"), ["m"], preferences)
    return model.requests[0].prompt


# --- A page pasted before the name is filled in ---------------------------------------------------
@pytest.mark.parametrize("profile", ["---\nname: YOUR NAME\nskills: [Python]\n---\n", None])
def test_a_pasted_page_waits_until_your_name_is_known(env: Any, profile: str | None) -> None:
    engine, data = env
    path = data / "profile" / "profile.md"
    if profile is None:
        path.unlink()
    else:
        path.write_text(profile)
    with session_factory(engine)() as session:
        _paste(session, "Signed in as Maya Thornton\nBuild models in Python.")
    sent: list[str] = []
    good = test_pipeline.handler()

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.decode())
        return good.send(request)

    client = httpx.Client(transport=httpx.MockTransport(handle))
    run_nightly(engine, InMemoryKeyStore(), SETTINGS, client, test_pipeline.NOW)
    assert any("extract structured facts" in text for text in sent)  # board postings are read
    assert not any("Maya Thornton" in text for text in sent)


# --- Usernames on a pasted page -------------------------------------------------------------------
@pytest.mark.parametrize(
    ("line", "username"),
    [
        ("Your profile: linkedin.com/in/mthornton", "mthornton"),  # listed under aliases
        ("Your profile: linkedin.com/in/mayathornton", "mayathornton"),  # made of the name
        ("People you know: linkedin.com/in/priyaraman", "priyaraman"),  # a contact's
    ],
)
def test_usernames_on_a_pasted_page_are_not_sent(env: Any, line: str, username: str) -> None:
    (env[1] / "profile" / "profile.md").write_text(
        "---\nname: Maya Thornton\naliases: [mthornton]\nskills: [Python]\n---\n"
    )
    with session_factory(env[0])() as session:
        session.add(Person(full_name="Priya Raman"))
        job = _paste(session, f"Build models.\n{line}")
        model = FakeProvider("free", replies=['{"level": "entry"}'], trains_on_data=True)
        read_posting(session, Router([model]), job, ["free"])
    assert "Build models." in model.requests[0].prompt
    assert username not in model.requests[0].prompt


# --- "Last, First" matches two items of a list ----------------------------------------------------
@pytest.mark.parametrize(
    ("contact", "skills"),
    [("Julia R.", ["Python", "R", "Julia"]), ("Ruby C.", ["C", "Ruby", "SQL"])],
)
def test_a_contact_with_a_last_initial_does_not_remove_skills(
    session: Session, contact: str, skills: list[str]
) -> None:
    session.add(Person(full_name=contact))
    session.commit()
    prompt = _score_prompt(session, ProfileDoc(name="Maya Thornton", skills=skills))
    assert f"Skills: {', '.join(skills)}" in prompt


def test_a_contact_does_not_remove_a_state_and_the_next_city(session: Session) -> None:
    session.add(Person(full_name="Austin Ma"))
    session.commit()
    preferences = Preferences.model_validate(
        {"hard_constraints": {"locations": ["Boston, MA", "Austin, TX"]}}
    )
    prompt = _score_prompt(session, ProfileDoc(name="Maya Thornton"), preferences)
    assert "Locations: Boston, MA, Austin, TX" in prompt


# --- Courses taken for addresses and IDs ----------------------------------------------------------
@pytest.mark.parametrize(
    ("row", "kept"),
    [
        ("HIST 2100 The Silk Road 3.0 A", "HIST 2100 The Silk Road"),
        ("MUS 120 Abbey Road 3.0 A", "MUS 120 Abbey Road"),
        ("Course ID: CS101 Data Structures 4.0 A", "CS101 Data Structures"),
    ],
)
def test_a_course_on_a_transcript_is_kept(
    session: Session, tmp_path: Path, row: str, kept: str
) -> None:
    path = tmp_path / "transcript.txt"
    path.write_text(f"Maya Thornton\nFall 2024\n{row}\n")
    model = FakeProvider("m", replies=[json.dumps({"skills": ["Python"]})])
    doc = ProfileDoc(name="Maya Thornton")
    extract_and_save(session, Router([model]), "transcript", path, doc, ["m"])
    assert kept in model.requests[0].prompt


def test_an_accepted_course_reaches_scoring(session: Session) -> None:
    course = {"code": "HIST 2100", "title": "The Silk Road", "grade": "A"}
    facts = ProfileFacts.model_validate({"courses": [course]})
    session.add(
        ProfileExtraction(
            kind="transcript",
            file_sha256="f",
            prompt_version=1,
            facts=facts.model_dump(mode="json"),
            status="accepted",
            model_used="m",
        )
    )
    session.commit()
    assert "HIST 2100 The Silk Road (A)" in _score_prompt(session, ProfileDoc(name="Maya Thornton"))


# --- What the exceptions above must not let through -----------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "Maya Thornton, Boston, MA 2100 Silk Road 3.0 A",  # a state is no subject
        "MAYA WU 456 Maple Road Boston",
        "MAYA CHEN 456 Maple Road B, Boston",  # a surname is no subject, an apartment no grade
        "Lives at 2100 Silk Road A",
        "Student ID: CS101",
    ],
)
def test_an_address_or_id_that_looks_like_a_course_is_still_removed(text: str) -> None:
    sent = transcript_text(text, "Maya Thornton")
    assert "Road" not in sent and "CS101" not in sent


def test_a_contact_written_last_name_first_is_still_removed() -> None:
    for text in ("Referred by Ma, Austin, in June", "MA, AUSTIN", "Ma, Austin", "MA, Austin"):
        assert "ustin" not in remove_first_and_last(text, "Austin", "Ma")
    assert "Julia R" not in remove_first_and_last("Ask Julia R. about it", "Julia", "R")


def test_only_usernames_go_from_a_page_not_words_or_companies() -> None:
    text = "Nick the page. linkedin.com/company/acme, github.com/acme, github.com/nick, @nick-labs"
    assert remove_usernames(redact_profile_links(text), "Maya Thornton", ["nick"]) == (
        "Nick the page. linkedin.com/company/acme, github.com/acme, github.com/[name], @nick-labs"
    )
    assert redact_profile_links("(https://uk.linkedin.com/in/maya-t-1?x=1)") == "([link])"


def test_a_contact_in_capitals_is_removed_from_a_list_of_names() -> None:
    text = "People you know: CHEN, Bo, LI, Wei, ZHOU, Min"
    assert "Wei" not in remove_first_and_last(text, "Wei", "Li")


@pytest.mark.parametrize(
    ("name", "text", "kept"),
    [
        ("Sam Sung", "Partners such as Samsung Health, samsung.com", True),
        ("Chris Tian", "Christian Dior", True),
        ("Maya Thornton", "Signed in as mayathornton", False),
        ("Maya Thornton", "By MayaThornton", False),
        ("Maya Thornton", "GitHub: Mayathornton", False),
    ],
)
def test_a_word_that_is_both_names_joined_stays_in_a_posting(
    name: str, text: str, kept: bool
) -> None:
    assert (remove_usernames(text, name) == text) is kept
