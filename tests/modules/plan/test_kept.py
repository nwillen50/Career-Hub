"""Keeping a weekly plan and following progress against it (CH-241). Saved data only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, PlanBlock, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.applications import track
from careerhub.modules.jobs.reactions import react
from careerhub.modules.plan.kept import (
    Progress,
    keep_plan,
    kept_blocks,
    minutes_done_this_week,
    progress,
    set_done,
    start_over,
)
from careerhub.modules.plan.weekly import PlannedBlock, PlanTask, WeekPlan

NOW = datetime(2026, 10, 19, 13, tzinfo=UTC)
HOUR = timedelta(hours=1)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    db = session_factory(engine)()
    source = Source(kind="greenhouse", name="s", url="u", status="approved")
    company = Company(name="Acme", name_key="acme")
    db.add_all([source, company])
    db.flush()
    for n in (1, 2):
        db.add(
            Job(
                company_id=company.id,
                source_id=source.id,
                external_id=str(n),
                title=f"Job {n}",
                url="u",
                dedupe_key=str(n),
                first_seen_at=NOW,
                last_seen_at=NOW,
            )
        )
    db.commit()
    return db


def plan() -> WeekPlan:
    """An outreach and an apply block for job 1, and an apply block for job 2: an hour each."""
    tasks = [
        PlanTask("Message Ada", 60, kind="outreach", job_id=1),
        PlanTask("Apply 1", 60, job_id=1),
        PlanTask("Apply 2", 60, job_id=2),
    ]
    blocks = [
        PlannedBlock(task, NOW + n * HOUR, NOW + (n + 1) * HOUR) for n, task in enumerate(tasks)
    ]
    return WeekPlan(300, blocks)


def states(session: Session, now: datetime = NOW) -> list[str]:
    return [b.state for b in kept_blocks(session, now)]


def test_marking_blocks_done_and_not_done(session: Session) -> None:
    assert kept_blocks(session, NOW) == []
    assert keep_plan(session, plan(), NOW) == 3
    first = kept_blocks(session, NOW)[0].block
    assert set_done(session, first.id, True, NOW)
    assert progress(kept_blocks(session, NOW)) == Progress(1, 3, 60, 180)
    assert minutes_done_this_week(session, NOW) == 60
    assert set_done(session, first.id, False, NOW)
    assert states(session) == ["open"] * 3
    assert not set_done(session, 999, True, NOW)


def test_applying_in_the_tracker_finishes_the_apply_block(session: Session) -> None:
    keep_plan(session, plan(), NOW)
    track(session, 1, "applied")
    blocks = kept_blocks(session, NOW)
    # The message also covers job 2, at the same company, which is still to do.
    assert [(b.state, b.from_tracker) for b in blocks] == [
        ("open", False),
        ("done", True),
        ("open", False),
    ]
    assert progress(blocks) == Progress(1, 3, 60, 180)
    track(session, 2, "applied")
    # The message was meant to come before applying, so it no longer counts either way.
    blocks = kept_blocks(session, NOW)
    assert [b.state for b in blocks] == ["dropped", "done", "done"]
    assert progress(blocks) == Progress(2, 2, 120, 120)


def test_a_job_turned_down_drops_out_of_the_plan(session: Session) -> None:
    keep_plan(session, plan(), NOW)
    react(session, 1, "not_interested")
    assert states(session) == ["open", "dropped", "open"]
    react(session, 2, "not_interested")
    assert states(session) == ["dropped", "dropped", "dropped"]


def test_a_kept_plan_lasts_seven_days(session: Session) -> None:
    keep_plan(session, plan(), NOW)
    assert len(kept_blocks(session, NOW + timedelta(days=6, hours=23))) == 3
    later = NOW + timedelta(days=7)
    assert kept_blocks(session, later) == []
    old = session.query(PlanBlock).first()
    assert old is not None and not set_done(session, old.id, True, later)


def test_starting_over_keeps_what_was_done_and_deletes_nothing(session: Session) -> None:
    keep_plan(session, plan(), NOW)
    set_done(session, kept_blocks(session, NOW)[0].block.id, True, NOW)
    track(session, 2, "interviewing")
    start_over(session, NOW)
    assert kept_blocks(session, NOW) == []
    rows = session.query(PlanBlock).order_by(PlanBlock.id).all()
    assert [(r.done_at is not None, r.replaced_at is not None) for r in rows] == [
        (True, False),
        (False, True),
        (True, True),  # both: the Tracker finished it
    ]
    assert minutes_done_this_week(session, NOW) == 120


def test_a_closed_posting_and_a_job_withdrawn_unapplied_drop_out(session: Session) -> None:
    keep_plan(session, plan(), NOW)
    job = session.get(Job, 1)
    assert job is not None
    job.status = "closed"
    session.commit()
    track(session, 2, "interested")
    track(session, 2, "withdrawn")
    assert states(session) == ["dropped", "dropped", "dropped"]


def test_each_new_week_starts_with_the_whole_budget(session: Session) -> None:
    """Finishing a plan late in its week emptied the next week's plan."""
    keep_plan(session, plan(), NOW)
    late = NOW + timedelta(days=6)
    for kept in kept_blocks(session, late):
        set_done(session, kept.block.id, True, late)
    assert minutes_done_this_week(session, late) == 180
    assert minutes_done_this_week(session, NOW + timedelta(days=7)) == 0
