"""Suggestions, answers and notes in the conversation and on a job (CH-338). Made-up data."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Company, Feedback, Job, Proposal, Source, utcnow
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import Router
from careerhub.llm.fake import FakeProvider
from careerhub.modules.conversation import ask, build_context, name_boards
from careerhub.modules.jobs.filters import apply_filters
from careerhub.modules.jobs.interests import suggestions
from careerhub.modules.jobs.scoring import facts_line
from careerhub.modules.jobs.tailoring import tailor_job
from careerhub.modules.proposals import PreferenceChange, ProposalError, accept, propose
from careerhub.profile.files import load_preferences, preferences_path
from careerhub.profile.models import ProfileDoc
from careerhub.web.job_detail import tailoring_notes

NOTES = {"lead_with": ["Your Python tool"], "gaps": ["No SQL"], "resume_suggestions": ["Reorder"]}


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile" / "profile.md").write_text("---\nname: Robin Sample\n---\n")
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    with session_factory(engine)() as opened:
        yield opened


def make_job(session: Session, title: str, place: str, company: str = "Acme", **facts: Any) -> Job:
    source = session.query(Source).first() or Source(
        kind="greenhouse", name="s", url="u", status="approved"
    )
    n = session.query(Job).count() + 1
    firm = session.query(Company).filter_by(name=company).first() or Company(
        name=company, name_key=company.lower()
    )
    session.add_all([source, firm])
    session.flush()
    job = Job(
        company=firm, source_id=source.id, external_id=str(n), title=title, url=f"https://x.com/{n}",
        location=place, dedupe_key=f"k{n}", first_seen_at=utcnow(), last_seen_at=utcnow(),
        raw_text="We hire recent graduates to analyze data.", structured_fields={"fields": facts},
    )  # fmt: skip
    session.add(job)
    session.flush()
    session.add(
        Assessment(job_id=job.id, filter_passed=True, fit_score=88.0, explanation="Great fit.")
    )
    session.commit()
    return job


def chat(session: Session, question: str, answer: dict[str, Any]) -> tuple[Any, str]:
    model = FakeProvider("m", replies=[json.dumps(answer)])
    result = ask(session, Router([model]), ["m"], question, "", "Robin Sample", [])
    return result, model.requests[0].prompt


def change(key: str, action: str, value: str | bool) -> PreferenceChange:
    return PreferenceChange.model_validate({"key": key, "action": action, "value": value})


@pytest.mark.parametrize("value", ["Austin, Denver", "Austin, TX; Denver, CO", "Austin and Denver"])
def test_two_places_in_one_suggestion_are_not_saved_as_one_place(
    session: Session, value: str
) -> None:
    """The form asks about these (CH-314); the conversation saves one place that hides both."""
    preferences_path().write_text('hard_constraints:\n  locations: ["Boston, MA"]\n')
    try:
        accept(session, propose(session, change("locations", "add", value)).id)
    except ProposalError:
        return  # saying "one at a time" is fine too
    saved = load_preferences()
    assert saved
    for place in ("Austin, TX", "Denver, CO"):
        job = make_job(session, "Analyst", place)
        assert apply_filters(job, None, saved.hard_constraints).passed, place


def test_two_companies_in_one_suggestion_leave_both_out(session: Session) -> None:
    try:
        accept(session, propose(session, change("excluded_companies", "add", "Acme, Globex")).id)
    except ProposalError:
        return
    saved = load_preferences()
    assert saved
    for name in ("Acme", "Globex"):
        job = make_job(session, "Analyst", "Boston, MA", name)
        assert not apply_filters(job, None, saved.hard_constraints).passed, name


def test_the_last_way_of_working_cannot_be_turned_off(session: Session) -> None:
    """The form refuses this: every job would be filtered out."""
    preferences_path().write_text("hard_constraints: {remote_ok: false, hybrid_ok: false}\n")
    with pytest.raises(ProposalError):
        propose(session, change("onsite_ok", "set", False))


@pytest.mark.parametrize(
    ("key", "saved", "asked"),
    [
        ("locations", '"Boston, MA"', "Boston"),
        ("excluded_companies", '"Acme, Inc."', "Acme"),
    ],
)
def test_removing_something_under_a_shorter_name_does_not_claim_it_is_gone(
    session: Session, key: str, saved: str, asked: str
) -> None:
    preferences_path().write_text(f"hard_constraints:\n  {key}: [{saved}]\n")
    answer, _ = chat(
        session,
        f"Please remove {asked}",
        {"answer": "I can suggest that.", "change": change(key, "remove", asked).model_dump()},
    )
    assert "already say that" not in answer.text


def test_a_dropped_suggestion_is_mentioned(session: Session) -> None:
    """The answer says to press Accept below, and there is nothing below."""
    bad = {"key": "remote_ok", "action": "set", "value": "false"}
    answer, _ = chat(
        session,
        "Turn off remote jobs",
        {"answer": "I suggested turning remote off. Press Accept.", "change": bad},
    )
    assert answer.proposal_id is not None or "Not suggested" in answer.text


def test_a_pasted_board_link_reaches_the_model(session: Session) -> None:
    """ "never guess it", says the prompt, and the board name was cut out of the question."""
    _, prompt = chat(
        session, "Follow Acme: https://boards.greenhouse.io/acmerobotics", {"answer": "ok"}
    )
    assert "acmerobotics" in prompt


def test_a_guessed_year_is_not_a_fact_in_the_conversation(session: Session) -> None:
    job = make_job(
        session, "Analyst", "Boston, MA", graduation_latest="2024-06-01", start_date="2024-07-01"
    )
    assert "2024" not in facts_line(job)  # scoring leaves it out (CH-311, CH-327)
    assert "2024" not in build_context(session, None, "Robin Sample", [], job.id)


def test_a_job_your_rules_removed_says_why_in_the_conversation(session: Session) -> None:
    job = make_job(session, "Sales Analyst", "Boston, MA")
    row = session.query(Assessment).filter_by(job_id=job.id).one()
    row.filter_passed = False
    row.filter_results = {"reasons": ["title contains excluded word(s): sales"], "uncertain": []}
    session.commit()
    assert "excluded word" in build_context(session, None, "Robin Sample", [], job.id)


@pytest.mark.parametrize("odd", [{"notes": NOTES}, {}, {"leadWith": ["Python"]}])
def test_empty_tailoring_notes_are_asked_for_again(session: Session, odd: dict[str, Any]) -> None:
    job = make_job(session, "Analyst", "Boston, MA")
    model = FakeProvider("m", replies=[json.dumps(odd), json.dumps(NOTES)])
    doc = ProfileDoc(name="Robin Sample")
    tailor_job(session, Router([model]), job, doc, "Built a Python tool.", ["m"])
    row = session.query(Assessment).filter_by(job_id=job.id).one()
    assert row.tailoring and row.tailoring["notes"]["lead_with"] == ["Your Python tool"]


def test_data_science_does_not_cover_climate_science(session: Session) -> None:
    for _ in range(3):
        job = make_job(session, "Analyst", "Boston, MA", role_focus="climate science")
        session.add(Feedback(job_id=job.id, reaction="interested"))
    session.commit()
    assert [s.topic for s in suggestions(session, [])] == ["climate science"]
    assert [s.topic for s in suggestions(session, ["data science"])] == ["climate science"]


def test_the_before_and_after_shows_letters_with_accents(session: Session) -> None:
    proposal = propose(session, change("locations", "add", "Montréal, QC"))
    assert "Montréal, QC" in (proposal.diff or "")


def test_one_place_with_and_in_its_name_is_still_one(session: Session) -> None:
    for value in ("Trinidad and Tobago", "Portland, OR", "Rochester, New York"):
        assert propose(session, change("locations", "add", value)).status == "pending"


def test_another_portland_is_not_removed(session: Session) -> None:
    preferences_path().write_text('hard_constraints:\n  locations: ["Portland, OR"]\n')
    with pytest.raises(ProposalError, match="already say that"):
        propose(session, change("locations", "remove", "Portland, ME"))


def test_three_waiting_suggestions_cannot_turn_every_way_of_working_off(session: Session) -> None:
    ids = [propose(session, change(f"{m}_ok", "set", False)).id for m in ("remote", "hybrid")]
    last = propose(session, change("onsite_ok", "set", False)).id
    for number in ids:
        accept(session, number)
    with pytest.raises(ProposalError, match="last way of working"):
        accept(session, last)


def test_the_first_place_says_that_other_places_go(session: Session) -> None:
    proposal = propose(session, change("locations", "add", "Boston, MA"))
    assert "Only jobs in these places" in (proposal.diff or "")


@pytest.mark.parametrize("odd", ["", {}, [], False])
def test_an_empty_suggestion_does_not_lose_the_answer(session: Session, odd: Any) -> None:
    reply = json.dumps({"answer": "It fits.", "change": odd, "source": None, "rubric": None})
    model = FakeProvider("m", replies=[reply, reply])
    result = ask(session, Router([model]), ["m"], "Why is this first?", "", "Robin Sample", [])
    assert (result.ok, result.text, len(model.requests)) == (True, "It fits.", 1)


@pytest.mark.parametrize("odd", ["null", "none", {"key": None, "action": None, "value": None}])
def test_no_suggestion_in_other_words_adds_no_failure_note(session: Session, odd: Any) -> None:
    result, _ = chat(session, "Why is this first?", {"answer": "It fits.", "change": odd})
    assert result.text == "It fits."


@pytest.mark.parametrize("end", [".", ".)"])
def test_a_board_link_at_the_end_of_a_sentence_is_named(end: str) -> None:
    link = "https://boards.greenhouse.io/acmerobotics"
    assert "greenhouse board acmerobotics" in name_boards(f"Please follow {link}{end}")


def test_an_embed_link_is_not_the_board_embed() -> None:
    named = name_boards("Follow https://boards.greenhouse.io/embed/job_board?for=acme")
    assert "board embed" not in named


def test_an_old_waiting_suggestion_with_two_places_is_not_accepted(session: Session) -> None:
    """Saved before CH-338, so propose() never looked at it."""
    preferences_path().write_text('hard_constraints:\n  locations: ["Boston, MA"]\n')
    old = Proposal(
        kind="preference_change", title="Add", origin="conversation", target="preferences",
        body=change("locations", "add", "Austin, Denver").model_dump_json(),
        diff="hard_constraints.locations\n- ['Boston, MA']\n+ ['Boston, MA', 'Austin, Denver']",
    )  # fmt: skip
    session.add(old)
    session.commit()
    with pytest.raises(ProposalError):
        accept(session, old.id)


@pytest.mark.parametrize(
    ("value", "place"),
    [
        ("California and Texas", "Austin, TX"),
        ("California, Texas", "Austin, TX"),
        ("Boston & Austin", "Austin, TX"),
        ("Boston / New York", "Boston, MA"),
        ("Boston and Portland", "Boston, MA"),
        ("NYC and SF", "New York, NY"),
        ("Seattle, Portland", "Seattle, WA"),
        ("Germany and France", "Berlin, Germany"),
        ("Boston, Cambridge", "Boston, MA"),
    ],
)
def test_two_places_in_other_forms_do_not_hide_both(
    session: Session, value: str, place: str
) -> None:
    preferences_path().write_text("hard_constraints:\n  remote_ok: true\n")
    try:
        accept(session, propose(session, change("locations", "add", value)).id)
    except ProposalError:
        return
    saved = load_preferences()
    assert saved
    result = apply_filters(make_job(session, "Analyst", place), None, saved.hard_constraints)
    assert result.passed, result.reasons


@pytest.mark.parametrize(
    ("saved", "asked"),
    [
        ("Boston, MA", "Boston, Massachusetts"),
        ("Boston", "Boston, MA"),
        ("New York, NY", "NYC"),
        ("Washington, DC", "Washington DC"),
    ],
)
def test_removing_a_place_spelled_another_way(session: Session, saved: str, asked: str) -> None:
    preferences_path().write_text(f'hard_constraints:\n  locations: ["{saved}"]\n')
    assert propose(session, change("locations", "remove", asked)).status == "pending"


@pytest.mark.parametrize(
    "name", ["Acme, S.A.S.", "Acme, Oy", "Acme, K.K.", "Acme, S.L.", "Acme, KG"]
)
def test_a_company_with_a_foreign_legal_ending_is_one(session: Session, name: str) -> None:
    assert propose(session, change("excluded_companies", "add", name)).status == "pending"


def test_old_empty_notes_are_shown_as_no_notes(session: Session) -> None:
    empty = {"notes": {"lead_with": [], "gaps": [], "resume_suggestions": []}}
    assert not tailoring_notes(Assessment(tailoring=empty))


def test_a_stated_applied_data_science_is_not_asked_about_again(session: Session) -> None:
    for _ in range(3):
        job = make_job(session, "Analyst", "Boston, MA", role_focus="data science")
        session.add(Feedback(job_id=job.id, reaction="interested"))
    session.commit()
    assert suggestions(session, ["applied data science"]) == []


@pytest.mark.parametrize(
    "place",
    ["Washington, DC", "New York, New York", "Ontario, California", "Georgia, United States",
     "Dallas/Fort Worth", "London, Shoreditch", "Boston / Remote", "Toronto, Ontario, Canada",
     "Bosnia and Herzegovina", "Singapore, Singapore", "Portland, OR"],
)  # fmt: skip
def test_one_place_in_other_forms_is_not_refused(session: Session, place: str) -> None:
    assert propose(session, change("locations", "add", place)).status == "pending"
