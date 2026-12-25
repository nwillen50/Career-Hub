"""The Plan tab's buttons (CH-241)."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from zoneinfo import ZoneInfo

import pytest
import test_plan_tab
from a11y import check_page
from sqlalchemy.orm import Session
from test_plan_tab import MONDAY, web
from test_reactions import csrf, post
from test_today import add_job

from careerhub.core.models import Person, PlanBlock, Source, utcnow
from careerhub.core.settings import Settings, save_settings
from careerhub.modules.jobs.applications import track
from careerhub.modules.jobs.reactions import react
from careerhub.modules.plan.kept import keep_plan, kept_blocks, set_done, start_over
from careerhub.modules.plan.weekly import PlanTask, build_tasks
from careerhub.web.plan_view import gather_plan, suggest

session = test_plan_tab.session  # the same empty database


@pytest.fixture
def kept(session: Session) -> Session:
    """Two ranked jobs and their plan, kept now."""
    for n in (1, 2):
        add_job(session, n, 90 - n, title=f"Role <{n}>")
    keep_plan(session, suggest(session, MONDAY), utcnow())
    return session


def test_keep_mark_done_and_make_a_new_plan(session: Session) -> None:
    add_job(session, 1, 90)
    client = web(session)
    assert "Keep this plan" in client.get("/plan").text
    assert post(client, "/plan/keep", "").status_code == 303
    html = client.get("/plan").text
    total = len(kept_blocks(session, utcnow()))
    assert total >= 1 and f"0 of {total} block" in html and check_page(html) == []
    post(client, "/plan/keep", "")  # a second press changes nothing
    assert session.query(PlanBlock).count() == total
    done = re.search(r"/plan/blocks/\d+/done", html)
    assert done
    post(client, done.group(), "")
    html = client.get("/plan").text
    assert f"1 of {total} block" in html and "Not done" in html and check_page(html) == []
    post(client, "/plan/new", "")
    assert "Progress on this week" not in client.get("/plan").text


def test_titles_are_escaped_and_the_tracker_marks_a_block_done(kept: Session) -> None:
    track(kept, 1, "applied")
    html = web(kept).get("/plan").text
    assert "Role &lt;1&gt;" in html and "Role <1>" not in html
    assert "(from the Tracker)" in html and check_page(html) == []


def test_a_kept_plan_shows_local_times_and_stays_put(kept: Session) -> None:
    before = gather_plan(kept, utcnow())
    assert before == gather_plan(kept, utcnow() + timedelta(days=2))
    save_settings(Settings(timezone="Asia/Tokyo"))
    assert before.days[0].blocks[0].start != gather_plan(kept, utcnow()).days[0].blocks[0].start


def test_finished_time_comes_off_the_next_budget(kept: Session) -> None:
    now = utcnow()
    first = kept_blocks(kept, now)[0]
    set_done(kept, first.block.id, True, now)
    assert suggest(kept, now).budget_minutes == 300 - first.minutes


def test_bad_requests_are_refused(kept: Session) -> None:
    client = web(kept)
    assert post(client, "/plan/new", "", token="wrong").status_code == 403
    assert post(client, "/plan/blocks/0/done", "").status_code == 422
    assert post(client, "/plan/blocks/1/delete", "").status_code == 422
    assert post(client, "/plan/blocks/999/done", "").status_code == 303  # an old page: no change
    assert client.get("/plan/keep").status_code == 405
    assert all(b.state == "open" for b in kept_blocks(kept, utcnow()))


def test_one_message_covers_every_job_at_a_company(session: Session) -> None:
    """The plan suggested messaging the same person once per job."""
    later = add_job(session, 1, 90, deadline="2026-11-20")
    add_job(session, 2, 80, deadline="2026-10-22")
    add_job(session, 3, 70)
    session.add(Person(full_name="Ada Sample", company_id=later.company_id, how_known="friend"))
    session.commit()

    def messages() -> list[PlanTask]:
        tasks = build_tasks(session, ZoneInfo("America/New_York"), now=MONDAY)
        return [task for task in tasks if task.kind == "outreach"]

    (message,) = messages()
    assert message.due is not None and message.due.date() == date(2026, 10, 22)  # 11:59 p.m. Oct 21
    keep_plan(session, suggest(session, MONDAY), utcnow())
    kept_message = next(b for b in kept_blocks(session, utcnow()) if b.block.kind == "outreach")
    set_done(session, kept_message.block.id, True, utcnow())
    assert messages() == []


def test_an_application_marked_done_is_not_planned_again(kept: Session) -> None:
    now = utcnow()
    done = next(b.block for b in kept_blocks(kept, now) if b.block.job_id == 1)
    set_done(kept, done.id, True, now)
    start_over(kept, now)
    for later in (now, now + timedelta(days=9)):
        titles = [block.task.title for block in suggest(kept, later).blocks]
        assert not any("Role <1>" in title for title in titles)


def test_two_tabs_keep_the_plan_once(session: Session) -> None:
    add_job(session, 1, 90)
    client = web(session)
    token = csrf(client)
    with ThreadPoolExecutor(4) as pool:
        sent = [pool.submit(post, client, "/plan/keep", "", token=token) for _ in range(4)]
    assert {reply.result().status_code for reply in sent} == {303}
    assert session.query(PlanBlock).count() == 1


def add_source(session: Session) -> int:
    source = Source(kind="lever", name="Other", url="other", status="approved")
    session.add(source)
    session.flush()
    return source.id


def know_someone(session: Session, company_id: int) -> None:
    session.add(Person(full_name="Ada Sample", company_id=company_id, how_known="friend"))
    session.commit()


@pytest.mark.parametrize("deadline", ["2026-10-19", "2026-10-01"])
def test_a_passed_deadline_does_not_cost_the_company_its_message(
    session: Session, deadline: str
) -> None:
    late = add_job(session, 1, 60, deadline=deadline)  # MONDAY is 2026-10-19
    add_job(session, 2, 90)
    know_someone(session, late.company_id)
    messages = [b.task for b in suggest(session, MONDAY).blocks if b.task.kind == "outreach"]
    assert [task.job_id for task in messages] == [2]


@pytest.mark.parametrize("how", ["closed", "not interested", "applied"])
def test_the_message_stays_while_another_job_there_is_open(session: Session, how: str) -> None:
    first = add_job(session, 1, 60, deadline="2026-10-30")  # due first, so it carries the message
    second = add_job(session, 2, 90)
    know_someone(session, first.company_id)
    keep_plan(session, suggest(session, MONDAY), utcnow())

    def message() -> str:
        return next(b.state for b in kept_blocks(session, utcnow()) if b.block.kind == "outreach")

    for job in (first, second):
        assert message() == "open"
        if how == "closed":
            job.status = "closed"
            session.commit()
        elif how == "applied":
            track(session, job.id, "applied")
        else:
            react(session, job.id, "not_interested")
    assert message() == "dropped"


def test_correcting_the_tracker_brings_the_job_back(session: Session) -> None:
    job = add_job(session, 1, 60)
    keep_plan(session, suggest(session, MONDAY), utcnow())
    track(session, job.id, "applied")
    start_over(session, utcnow())
    assert suggest(session, MONDAY).blocks == []
    assert suggest(session, utcnow()).budget_minutes < 300  # the time still counts
    track(session, job.id, "interested")
    assert [block.task.job_id for block in suggest(session, MONDAY).blocks] == [job.id]


@pytest.mark.parametrize("same_source", [False, True])
def test_a_finished_job_is_not_planned_again_from_its_copy(
    session: Session, same_source: bool
) -> None:
    """A copy is another source's posting. At one source, the same title twice is two openings."""
    job, copy = add_job(session, 1, 60), add_job(session, 2, 50)
    copy.dedupe_key = job.dedupe_key
    if not same_source:
        copy.duplicate_of_id = job.id
        copy.source_id = add_source(session)
    session.commit()
    keep_plan(session, suggest(session, MONDAY), utcnow())
    kept = next(b for b in kept_blocks(session, utcnow()) if b.block.job_id == job.id)
    set_done(session, kept.block.id, True, utcnow())
    start_over(session, utcnow())
    job.status = "closed"  # so the copy stands in for it
    session.commit()
    planned = [block.task.job_id for block in suggest(session, MONDAY).blocks]
    assert planned == ([copy.id] if same_source else [])
