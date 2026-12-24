"""Once jobs are dealt with, everything moves on to the ones that are left (CH-291)."""

from __future__ import annotations

import types
from datetime import timedelta
from typing import Any

import pytest
import test_plan_tab
from sqlalchemy.orm import Session
from test_plan_tab import web
from test_today import add_job, local_today

from careerhub import pipeline
from careerhub.cli import _plan
from careerhub.core.models import Job, utcnow
from careerhub.core.settings import Settings
from careerhub.modules.conversation import build_context
from careerhub.modules.jobs.explore import choose
from careerhub.modules.jobs.reactions import react
from careerhub.modules.jobs.todo import jobs_to_prepare
from careerhub.modules.plan.kept import keep_plan, kept_blocks, set_done, start_over
from careerhub.profile.models import ProfileDoc
from careerhub.web.plan_view import suggest
from careerhub.web.shortlist import write_shortlist
from careerhub.web.today import gather_today

session = test_plan_tab.session  # the fixture


@pytest.fixture
def jobs(session: Session) -> list[Job]:
    """Return seven ranked jobs: five applied for, "Role 6" Interested, "Role 7" not looked at."""
    found = [add_job(session, n, 95 - n) for n in range(1, 8)]
    for job in found[:5]:
        react(session, job.id, "applied")
    react(session, found[5].id, "interested")
    return found


def test_notes_are_written_for_jobs_still_to_apply_to(
    session: Session, jobs: list[Job], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []

    def note(_session: Any, _router: Any, job: Job, *_: Any) -> None:
        asked.append(job.id)

    monkeypatch.setattr(pipeline, "tailor_job", note)
    monkeypatch.setattr(
        pipeline,
        "find_resume",
        lambda: (types.SimpleNamespace(read=lambda: types.SimpleNamespace(text="t")), None),
    )
    setup: Any = types.SimpleNamespace(router=None, built=("local-8b",))
    settings = Settings(model_routes={"tailor": ("local-8b",)})
    report = pipeline.NightlyReport()
    pipeline._tailor_top_jobs(session, setup, settings, ProfileDoc(name="J"), report)
    assert asked == [jobs[5].id, jobs[6].id]  # the chosen one first


def test_the_shortlist_page_and_a_question_are_about_the_jobs_on_today(
    session: Session, jobs: list[Job]
) -> None:
    on_today = [entry.title for entry in gather_today(session).jobs]
    assert on_today == ["Role 7"]
    html = write_shortlist(session, utcnow()).read_text()
    context = build_context(session, None, "", [], None)
    for text in (html, context):
        assert "Role 7" in text and "Role 1" not in text and "Role 6" not in text


def test_today_says_so_when_every_job_was_dealt_with(session: Session, jobs: list[Job]) -> None:
    react(session, jobs[6].id, "not_interested", "pay")
    page = web(session).get("/today").text
    assert "You have dealt with every ranked job" in page and "Nothing ranked yet" not in page
    assert "Nothing to show yet" in write_shortlist(session, utcnow()).read_text()


def test_a_job_past_its_deadline_comes_last_and_is_no_pick(session: Session) -> None:
    yesterday = (local_today() - timedelta(days=1)).isoformat()
    over = add_job(session, 1, 95, deadline=yesterday)
    for n in range(2, 5):
        add_job(session, n, 80 - n)
    assert [entry.title for entry in gather_today(session).jobs][-1] == over.title
    today = add_job(session, 9, 60, deadline=local_today().isoformat())
    assert gather_today(session).jobs[-2].title == today.title  # today still counts
    for n in range(10, 13):
        add_job(session, n, 90)
    assert over.id not in [job.id for job, _ in choose(session, [], 9, 50)]


def test_hub_plan_has_what_is_left_of_the_week(
    session: Session, capsys: pytest.CaptureFixture[str]
) -> None:
    for n in range(1, 6):
        add_job(session, n, 95 - n)
    now = utcnow()
    keep_plan(session, suggest(session, now), now)
    set_done(session, kept_blocks(session, now)[0].block.id, True, now)
    start_over(session, now)
    left = suggest(session, now).budget_minutes / 60
    assert _plan(session) == 0
    assert f"of {left:g}h left; " in capsys.readouterr().out


def test_a_chosen_job_far_down_the_list_gets_notes(session: Session) -> None:
    found = [add_job(session, n, 95 - n) for n in range(1, 31)]
    react(session, found[24].id, "interested")
    assert jobs_to_prepare(session, 5)[0][0].id == found[24].id


def test_a_deadline_tonight_shows_behind_hundreds_of_better_jobs(session: Session) -> None:
    add_job(session, 1, 10, deadline=local_today().isoformat())
    for n in range(2, 210):
        add_job(session, n, 60)
    assert [item.title for item in gather_today(session).deadlines] == ["Role 1"]
