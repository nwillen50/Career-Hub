"""What the weekly plan shows: gaps in its tests, found by breaking the code. Invented data only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Company, Job, Person, PlanBlock, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.settings import Settings
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.applications import track
from careerhub.modules.network.interactions import log_interaction
from careerhub.modules.plan.freebusy import Interval, free_windows
from careerhub.modules.plan.kept import (
    keep_plan,
    kept_blocks,
    minutes_done_this_week,
    set_done,
    start_over,
)
from careerhub.modules.plan.suggest import suggest_week
from careerhub.modules.plan.weekly import PlanTask, build_tasks, plan_week, stated_due
from careerhub.profile.files import preferences_path
from careerhub.profile.models import PlanSettings
from careerhub.web.plan_view import suggest

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 21, 13, tzinfo=UTC)  # a Wednesday, 9:00 in New York
HOUR = timedelta(hours=1)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    db = session_factory(engine)()
    db.add(Source(kind="greenhouse", name="s", url="u", status="approved"))
    db.commit()
    return db


def add_job(
    db: Session, number: int, score: float, company: str = "Acme", deadline: str | None = None
) -> Job:
    firm = db.query(Company).filter_by(name=company).first() or Company(
        name=company, name_key=company.lower()
    )
    job = Job(
        company=firm, source_id=1, external_id=str(number), title=f"Role {number}",
        url=f"https://example.com/{number}", dedupe_key=f"k{number}",
        first_seen_at=NOW, last_seen_at=NOW, structured_fields={"fields": {"deadline": deadline}},
    )  # fmt: skip
    db.add(job)
    db.flush()
    db.add(Assessment(job_id=job.id, filter_passed=True, fit_score=score))
    db.commit()
    return job


def titles(tasks: list[PlanTask]) -> list[str]:
    return [task.title for task in tasks]


def test_a_block_may_end_exactly_at_the_deadline() -> None:
    task = PlanTask("close call", 60, due=NOW + HOUR)
    plan = plan_week([task], [Interval(NOW, NOW + HOUR)], 300, NY)
    assert [block.end for block in plan.blocks] == [NOW + HOUR]


def test_the_limit_for_one_day_counts_the_evening_to_the_users_day() -> None:
    """21:00 in New York is already tomorrow in UTC, but still the same day for the user."""
    evening = datetime(2026, 10, 21, 18, tzinfo=NY)
    free = [Interval(evening, evening + 2 * HOUR), Interval(evening + 3 * HOUR, evening + 5 * HOUR)]
    free = [Interval(gap.start.astimezone(UTC), gap.end.astimezone(UTC)) for gap in free]
    plan = plan_week([PlanTask(f"t{n}", 60) for n in range(4)], free, 240, NY)
    assert len(plan.blocks) == 2
    assert {item.reason for item in plan.unplaced} == {
        "the free time left is on days that already have enough planned"
    }


def test_a_gap_of_exactly_the_shortest_length_is_used() -> None:
    day = Interval(NOW, NOW + 2 * HOUR)
    busy = [Interval(NOW + timedelta(minutes=30), NOW + 2 * HOUR)]
    assert [gap.minutes for gap in free_windows(busy, [day], 30)] == [30]


@pytest.mark.parametrize(("days", "planned"), [(29, False), (31, True)])
def test_a_logged_contact_rests_messages_for_thirty_days(
    session: Session, days: int, planned: bool
) -> None:
    job = add_job(session, 1, 80)
    person = Person(full_name="Ann Example", company_id=job.company_id, linkedin_connected=True)
    session.add(person)
    session.commit()
    log_interaction(session, person.id, "email", occurred_at=NOW - timedelta(days=days))
    found = titles(build_tasks(session, NY, now=NOW))
    assert ("Message Ann Example about Acme" in found) is planned


def test_of_the_chosen_jobs_those_closing_this_week_take_the_places(session: Session) -> None:
    best = add_job(session, 1, 95, "One")
    later = add_job(session, 2, 90, "Two", "2026-11-20")
    soon = add_job(session, 3, 60, "Three", "2026-10-26")
    for job in (best, later, soon):
        track(session, job.id, "interested", now=NOW)
    tasks = build_tasks(session, NY, PlanSettings(tasks_per_plan=2), NOW)
    assert [task.job_id for task in tasks] == [soon.id, best.id]


def test_a_message_serves_the_chosen_job_also_when_another_closes_first(session: Session) -> None:
    chosen = add_job(session, 1, 80, deadline="2026-10-30")
    ranked = add_job(session, 2, 70, deadline="2026-10-26")
    track(session, chosen.id, "interested", now=NOW)
    session.add(Person(full_name="Ann Example", company_id=1, linkedin_connected=True))
    session.commit()
    (message,) = [t for t in build_tasks(session, NY, now=NOW) if t.kind == "outreach"]
    assert message.job_id == ranked.id and message.chosen


def test_a_message_too_late_for_one_job_is_meant_for_the_next(session: Session) -> None:
    """20 minutes are left for the first job's message, which takes 30."""
    now = datetime(2026, 10, 21, 23, 39, tzinfo=NY).astimezone(UTC)
    add_job(session, 1, 80, deadline="2026-10-22")
    second = add_job(session, 2, 70, deadline="2026-10-28")
    session.add(Person(full_name="Ann Example", company_id=1, linkedin_connected=True))
    session.commit()
    (message,) = [t for t in build_tasks(session, NY, now=now) if t.kind == "outreach"]
    assert message.job_id == second.id


def test_a_kept_message_is_due_the_day_before_its_job(session: Session) -> None:
    job = add_job(session, 1, 80, deadline="2026-10-28")
    block = PlanBlock(kind="outreach", job_id=job.id, title="Message", starts_at=NOW, ends_at=NOW)
    assert str(stated_due(block, job, NY)) == "2026-10-27"
    block.kind = "apply"
    assert str(stated_due(block, job, NY)) == "2026-10-28"


def test_pressing_done_again_keeps_the_first_time(session: Session) -> None:
    add_job(session, 1, 80)
    keep_plan(session, suggest_week(session, Settings(timezone="America/New_York"), 5, NOW), NOW)
    block = kept_blocks(session, NOW)[0].block
    set_done(session, block.id, True, NOW + HOUR)
    set_done(session, block.id, True, NOW + 2 * HOUR)
    assert block.done_at == NOW + HOUR


def test_nothing_more_is_planned_once_the_budget_is_done(session: Session) -> None:
    """A half hour message must not slip in after the week's hours are used."""
    preferences_path().parent.mkdir()
    preferences_path().write_text("weekly_time_budget_hours: 1.5\n")
    job = add_job(session, 1, 80)
    add_job(session, 2, 70, "Beta")
    for company in (job.company_id, job.company_id + 1):
        session.add(Person(full_name="Ann", company_id=company, linkedin_connected=True))
    session.commit()
    keep_plan(session, suggest(session, NOW), NOW)
    for kept in kept_blocks(session, NOW):
        set_done(session, kept.block.id, True, NOW)
    assert minutes_done_this_week(session, NOW) == 90
    start_over(session, NOW + HOUR)
    plan = suggest(session, NOW + 2 * HOUR)
    assert plan.blocks == [] and plan.unplaced


def test_a_kept_block_is_dropped_when_your_rules_hide_the_job_since(session: Session) -> None:
    hidden, chosen = add_job(session, 1, 80), add_job(session, 2, 70)
    keep_plan(session, suggest_week(session, Settings(), 5, NOW), NOW)
    for row in session.query(Assessment):
        row.filter_passed = False
    track(session, chosen.id, "interested", now=NOW)
    states = {kept.block.job_id: kept.state for kept in kept_blocks(session, NOW)}
    assert states == {hidden.id: "dropped", chosen.id: "open"}


def test_a_message_and_its_application_that_fill_the_budget_together_both_stay() -> None:
    tasks = [
        PlanTask("message", 30, 81, kind="outreach", job_id=1, chosen=True),
        PlanTask("apply", 90, 80, job_id=1, chosen=True),
        PlanTask("short", 30, 10, job_id=2, chosen=True),
    ]
    plan = plan_week(tasks, [Interval(NOW, NOW + 8 * HOUR)], 120, NY, 1.0)
    assert [block.task.title for block in plan.blocks] == ["message", "apply"]
