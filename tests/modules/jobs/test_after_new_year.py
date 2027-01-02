"""Nights after New Year: first days that passed, next rounds, and a graduate (CH-373)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
import test_pipeline
import test_scoring_v2
from sqlalchemy import select

from careerhub.core.models import Company, Job
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.settings import Settings
from careerhub.core.storage import session_factory
from careerhub.modules import conversation
from careerhub.modules.jobs import extract, scoring
from careerhub.modules.jobs.rounds import open_round
from careerhub.modules.jobs.scoring import current_rank_adjustments, ranked_jobs, why_moved
from careerhub.modules.plan.weekly import build_tasks
from careerhub.pipeline import run_nightly
from careerhub.profile.files import load_profile_doc
from careerhub.web import profile_view

env = test_pipeline.env
NOV, JAN = datetime(2026, 11, 10, 7, tzinfo=UTC), datetime(2027, 1, 3, 1, tzinfo=UTC)


def night(
    env: Any, patch: pytest.MonkeyPatch, now: datetime, text: str, deadline: str | None,
    settings: Settings = test_pipeline.SETTINGS,
) -> None:  # fmt: skip
    """Run a night at `now` with one job whose posting is `text`, read as due on `deadline`."""
    patch.setattr(extract, "utcnow", lambda: now)
    patch.setattr(conversation, "utcnow", lambda: now)
    job = {**test_pipeline.BOARD["jobs"][0], "content": text, "first_published": "2026-11-09"}
    patch.setitem(test_pipeline.BOARD, "jobs", [job])
    facts = {"level": "new_grad", "locations": ["Boston, MA"], "deadline": deadline}
    patch.setattr(test_pipeline, "EXTRACT", json.dumps(facts))
    client: httpx.Client = test_pipeline.handler()
    run_nightly(env[0], InMemoryKeyStore(), settings, client, now)


FIRST_ONLY = [
    "Priority deadline: December 15, 2026. Open until filled.",  # a control: this one passes
    "Priority will be given to applications received by December 15, 2026. Open until filled.",
    "Applications received by December 15 will be given priority. Open until filled.",
    "We will begin reviewing applications on December 15, 2026 and continue until filled.",
]


@pytest.mark.parametrize("text", FIRST_ONLY)
def test_an_open_job_is_not_over_after_its_priority_date(
    env: Any, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    night(env, monkeypatch, NOV, text, "2026-12-15")
    night(env, monkeypatch, JAN, text, "2026-12-15")
    with session_factory(env[0])() as session:
        adjust = current_rank_adjustments()
        ((job, _),) = ranked_jobs(session, now=JAN, **adjust)
        assert not any("deadline has passed" in why for why in why_moved(job, JAN, **adjust))
        assert build_tasks(session, adjust["zone"], now=JAN)


@pytest.mark.parametrize(
    "text",
    [
        "First round closes December 1, 2026. Second round closes January 12, 2027.",
        "Deadlines: December 1 (Round 1), January 12 (Round 2), February 9 (Round 3)",
        "Early applications: December 1\nRegular applications: January 12",
        "First round: 1 December. Second round: 12 January.",
        "Round 1 December 1. Round 2 January 12.",
    ],
)
def test_the_second_round_counts_after_new_year(text: str) -> None:
    assert open_round(text, date(2026, 12, 1), date(2027, 1, 2)) == date(2027, 1, 12)


def test_the_next_round_counts_on_a_night_without_a_model(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The correction needs no model, but is skipped when none can be used or the budget is out."""
    text = "Round 1: December 1. Round 2: January 20."
    night(env, monkeypatch, NOV, text, "2026-12-01")
    night(env, monkeypatch, JAN, text, None, Settings())
    with session_factory(env[0])() as session:
        job = session.scalars(select(Job)).one()
        assert job.structured_fields["fields"]["deadline"] == "2027-01-20"


def test_a_question_about_deadlines_is_sent_with_todays_date(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    night(env, monkeypatch, JAN, "Apply by January 8, 2027.", "2027-01-08")
    with session_factory(env[0])() as session:
        context = conversation.build_context(session, None, "Jane Sample", (), None)
    assert "deadline=2027-01-08" in context
    sent = context + conversation.load_prompt(conversation.PROMPT_NAME, conversation.PROMPT_VERSION)
    assert "Today is Saturday, 2027-01-02." in sent


@pytest.mark.parametrize(
    "text",
    [
        "Deadline: December 1, 2026. We look for 12 marketing interns and 5 may travel.",
        "Early application is encouraged, deadline December 1. 12 January is our anniversary.",
        "First round closes December 1, 2026.",
        "Priority is given to those who apply by December 1. Late applications will not be read.",
    ],
)
def test_a_last_day_stays_the_last_day(text: str) -> None:
    assert open_round(text, date(2026, 12, 1), date(2027, 1, 2)) == date(2026, 12, 1)


@pytest.mark.parametrize(("month", "word"), [(12, "expected"), (1, "graduated")])
def test_a_graduate_is_not_expected_to_graduate(
    env: Any, monkeypatch: pytest.MonkeyPatch, month: int, word: str
) -> None:
    now = datetime(2026 if month == 12 else 2027, month, 15, tzinfo=UTC)
    monkeypatch.setattr(profile_view, "utcnow", lambda: now)
    monkeypatch.setattr(scoring, "utcnow", lambda: now)
    (env[1] / "profile" / "profile.md").write_text(
        "---\nname: Jane Sample\nskills: [Python]\neducation:\n"
        "  - {school: Tufts University, degree: B.S. Physics, graduation: 2026-12-01}\n---\n"
    )
    with session_factory(env[0])() as session:
        assert f"({word} Dec 2026)" in str(profile_view.gather_profile(session))
    doc = load_profile_doc()
    job = Job(title="Engineer", company=Company(name="Acme", name_key="acme"))
    sent = scoring.build_request(job, doc, test_scoring_v2.RUBRIC).prompt
    said = "graduated" if word == "graduated" else "expected graduation"
    assert f"Tufts University, {said} December 2026" in sent
    # The words that decide whether jobs are scored again stay as they were.
    assert "expected graduation" in str(scoring.profile_snapshot(doc, None, None))
