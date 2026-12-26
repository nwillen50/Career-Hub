"""Faults found by using every page for a week (CH-317). Invented people and jobs."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
import test_plan_tab
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_plan_tab import web
from test_reactions import post
from test_today import add_job

from careerhub.core.models import Application, Person, PlanBlock, utcnow
from careerhub.modules.jobs.applications import track
from careerhub.modules.jobs.manual import ManualJobError
from careerhub.modules.jobs.manual import add_job as add_by_link
from careerhub.modules.jobs.reactions import react, settled_job_ids
from careerhub.modules.network.interactions import set_contact_details
from careerhub.modules.plan.weekly import PlanTask, plan_week
from careerhub.web.plan_view import gather_plan

session = test_plan_tab.session  # the fixture


@pytest.mark.parametrize("phone", ["(555) 010-0199", "555-010-0199", "+1 (555) 010-0199"])
def test_common_phone_formats_are_accepted(session: Session, phone: str) -> None:
    person = Person(full_name="Riley Sample")
    session.add(person)
    session.commit()
    assert set_contact_details(session, person.id, None, phone).phone == phone


def test_a_job_revived_in_the_tracker_is_planned_again(session: Session) -> None:
    job = add_job(session, 1, 90)
    react(session, job.id, "interested")
    row = session.scalars(select(Application)).one()
    row.next_step = "ask about the team"  # so turning it down keeps the row
    session.commit()
    react(session, job.id, "not_interested", "pay")
    assert job.id in settled_job_ids(session)
    row = session.scalars(select(Application)).one()
    revived = "reached_out" if row.status == "interested" else "interested"
    row.next_step = "changed a note only"
    session.commit()
    assert job.id in settled_job_ids(session)  # a note is no change of mind
    track(session, job.id, revived)
    session.commit()
    assert job.id not in settled_job_ids(session)
    react(session, job.id, "not_interested", "pay")
    assert job.id in settled_job_ids(session)  # the latest choice counts
    track(session, job.id, "withdrawn")
    track(session, job.id, revived)  # as it was when it was turned down
    assert job.id not in settled_job_ids(session)


def test_a_jobs_page_says_where_you_stand(session: Session) -> None:
    job, other = add_job(session, 1, 90), add_job(session, 2, 80)
    client = web(session)
    assert "status" not in client.get(f"/jobs/{other.id}").text.split("Fit score")[1][:80]
    track(session, job.id, "rejected")
    other.status = "closed"
    session.commit()
    assert "in your Tracker: Rejected" in client.get(f"/jobs/{job.id}").text
    assert "the posting has closed" in client.get(f"/jobs/{other.id}").text


def test_the_plan_shows_the_whole_budget_and_what_is_done(session: Session) -> None:
    for number in range(1, 6):
        add_job(session, number, 90 - number)
    client = web(session)
    post(client, "/plan/keep", "")
    block = session.scalars(select(PlanBlock).order_by(PlanBlock.id)).first()
    assert block is not None
    post(client, f"/plan/blocks/{block.id}/done", "")
    post(client, "/plan/new", "")
    view = gather_plan(session)
    minutes = int((block.ends_at - block.starts_at) / timedelta(minutes=1))
    assert (view.budget_minutes, view.done_minutes) == (300, minutes)
    assert view.used.endswith("planned of your 5h a week, and 1h 30m already done")


def test_a_task_too_long_for_the_rest_of_the_budget_says_so() -> None:
    from zoneinfo import ZoneInfo

    from careerhub.modules.plan.freebusy import Interval

    now = utcnow()
    free = [Interval(now, now + timedelta(hours=9))]
    tasks = [PlanTask("a", 90), PlanTask("b", 90)]
    plan = plan_week(tasks, free, 120, ZoneInfo("America/New_York"), daily_share=1.0)
    assert [u.reason for u in plan.unplaced] == ["the weekly time budget is too short for it now"]


def test_a_filter_keeps_the_sort(session: Session) -> None:
    track(session, add_job(session, 1, 90).id, "applied")
    session.commit()
    page = web(session).get("/tracker?sort=applied&dir=desc").text
    assert '<input type="hidden" name="sort" value="applied">' in page
    assert '<input type="hidden" name="dir" value="desc">' in page


def test_adding_a_job_offline_says_what_to_do(session: Session) -> None:
    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(offline)) as client,
        pytest.raises(ManualJobError, match="Check your internet connection"),
    ):
        add_by_link(session, "https://boards.greenhouse.io/acme/jobs/123", client=client)
