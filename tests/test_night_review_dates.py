"""Small faults in dates, budgets and picks, found by the Dec 29 night review (CH-333)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Application, Assessment, ExplorationPick, Job, Source, utcnow
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.applications import set_next_step, track, tracker_rows
from careerhub.modules.jobs.explore import current_picks
from careerhub.modules.jobs.store import NormalizedJob, store_jobs
from careerhub.modules.plan import WeekPlan
from careerhub.modules.plan.kept import keep_plan, kept_blocks, set_done, start_over
from careerhub.modules.plan.weekly import PlannedBlock, PlanTask
from careerhub.profile.files import preferences_path
from careerhub.web.plan_view import suggest

NOW = datetime(2027, 1, 20, 15, tzinfo=UTC)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data" / "profile").mkdir(parents=True)
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def jobs(session: Session, count: int = 1, deadline: str | None = None) -> list[Job]:
    source = Source(kind="greenhouse", name="b", url="https://b.example", status="approved")
    session.add(source)
    session.commit()
    listing = [
        NormalizedJob(f"Company{i}", str(i), f"Role {i}", f"https://b.example/{i}", "Boston")
        for i in range(count)
    ]
    store_jobs(session, source, listing, now=NOW - timedelta(days=2))
    found = session.query(Job).order_by(Job.id).all()
    for job in found:
        job.structured_fields = {"fields": {"deadline": deadline}}
        session.add(Assessment(job_id=job.id, filter_passed=True, filter_results={}, fit_score=80))
    session.commit()
    return found


@pytest.mark.parametrize("between", ["reached_out", "note"])
def test_the_applied_date_is_the_day_you_applied(session: Session, between: str) -> None:
    (job,) = jobs(session)
    today = utcnow()  # edits stamp the real clock

    def on(days_ago: float, status: str) -> datetime:
        when = today - timedelta(days=days_ago)
        entry = track(session, job.id, status, when)
        session.execute(update(Application).values(updated_at=when))
        session.commit()
        session.refresh(entry)
        return when

    on(30, "applied")  # the wrong row
    on(28, "interested")  # noticed two days later
    if between == "reached_out":
        on(10, "reached_out")
    else:
        set_next_step(session, 1, "finish the cover letter")
    really = on(0, "applied")
    assert [r.applied_at for r in tracker_rows(session, now=really)] == [really]
    assert tracker_rows(session, "applied_no_reply", now=really) == []


def test_what_is_left_of_the_budget_is_not_a_minute_short(session: Session) -> None:
    preferences_path().write_text(
        "weekly_time_budget_hours: 5\nplan: {apply_minutes: 50, daily_share: 1}\n"
    )
    found = jobs(session, 6)
    blocks = [
        PlannedBlock(PlanTask("a", 50, job_id=job.id), start, start + timedelta(minutes=50))
        for job, start in ((found[0], NOW), (found[1], NOW + timedelta(hours=1)))
    ]
    keep_plan(session, WeekPlan(300, blocks), NOW)
    for kept in kept_blocks(session, NOW):
        set_done(session, kept.block.id, True, NOW)
    start_over(session, NOW)
    # 300 - 100 = 200 minutes: room for the four others
    assert len(suggest(session, NOW).blocks) == 4


def test_a_pick_whose_deadline_has_passed_leaves_today(session: Session) -> None:
    (job,) = jobs(session, deadline="2027-01-19")
    session.add(ExplorationPick(job_id=job.id, picked_on=date(2027, 1, 19), reason="r"))
    session.commit()
    assert current_picks(session, date(2027, 1, 19), 1)
    assert current_picks(session, date(2027, 1, 20), 1) == []
