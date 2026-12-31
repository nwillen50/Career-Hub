"""The plan and the Tracker over several weeks (CH-352). Made-up data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import test_plan_tab
from sqlalchemy.orm import Session
from test_today import add_job

from careerhub.core.models import Application, Job, Person, Source
from careerhub.core.settings import Settings, save_settings
from careerhub.modules.jobs.applications import mark_ghosted, track, tracker_rows
from careerhub.modules.network.interactions import log_interaction
from careerhub.modules.plan import suggest_week
from careerhub.modules.plan.kept import keep_plan, kept_blocks
from careerhub.web.plan_view import gather_plan, suggest
from careerhub.web.today import gather_today

session = test_plan_tab.session
NEW_YORK = ZoneInfo("America/New_York")
#: A Monday morning at home.
MONDAY = datetime(2027, 1, 4, 9, tzinfo=NEW_YORK).astimezone(UTC)


def at_home() -> None:
    save_settings(Settings(timezone="America/New_York"))


def know(session: Session, job: Job, name: str = "Ana Sample") -> Person:
    person = Person(
        full_name=name, company_id=job.company_id, origin="manual", how_known="old colleague"
    )
    session.add(person)
    session.commit()
    return person


def open_copy(session: Session, job: Job) -> Job:
    """Give `job` a posting on another board, scored too, linked to it as Career Hub does."""
    source = Source(kind="lever", name="board", url="b", status="approved")
    session.add(source)
    session.flush()
    copy = add_job(session, 900, 60, title=job.title, deadline="2027-01-07")
    copy.source_id, copy.dedupe_key, copy.duplicate_of_id = source.id, job.dedupe_key, job.id
    session.commit()
    return copy


def test_a_kept_deadline_stays_on_its_day_in_another_time_zone(session: Session) -> None:
    """Kept in New York for January 5; in London the plan must not say January 6."""
    at_home()
    add_job(session, 1, 90, deadline="2027-01-05")
    keep_plan(session, suggest(session, MONDAY), MONDAY)

    def shown() -> list[str | None]:
        view = gather_plan(session, MONDAY + timedelta(hours=1))
        return [block.due for day in view.days for block in day.blocks]

    assert shown() == ["Tue Jan 05"]
    save_settings(Settings(timezone="Europe/London"))
    today = gather_today(session, MONDAY + timedelta(hours=1))
    assert [d.when.isoformat() for d in today.deadlines] == ["2027-01-05"]
    assert shown() == ["Tue Jan 05"]


def test_a_kept_block_stays_while_another_posting_of_the_job_is_open(session: Session) -> None:
    at_home()
    job = add_job(session, 1, 60, deadline="2027-01-07")
    copy = open_copy(session, job)
    track(session, job.id, "interested")
    keep_plan(session, suggest(session, MONDAY), MONDAY)
    assert [k.state for k in kept_blocks(session, MONDAY)] == ["open"]
    job.status = "closed"  # the first site dropped it; the other still lists it
    session.commit()
    assert [row.posting_closed for row in tracker_rows(session)] == [False]
    assert copy.status != "closed"
    assert [k.state for k in kept_blocks(session, MONDAY)] == ["open"]


def test_a_chosen_job_keeps_its_place_when_only_its_first_posting_closed(session: Session) -> None:
    at_home()
    job = add_job(session, 1, 60, deadline="2027-01-07")
    copy = open_copy(session, job)
    for n in range(2, 8):
        add_job(session, n, 90 - n, company=f"Firm {n}")
    track(session, job.id, "interested")
    assert job.id in [b.task.job_id for b in suggest(session, MONDAY).blocks]
    job.status = "closed"
    session.commit()
    assert [row.posting_closed for row in tracker_rows(session)] == [False]
    assert copy.id in [b.task.job_id for b in suggest(session, MONDAY).blocks]


def test_a_message_goes_with_the_job_it_can_still_help(session: Session) -> None:
    """At 21:30 no message can go out today, so one job due tomorrow must not take it."""
    at_home()
    urgent = add_job(session, 1, 90, deadline="2027-01-05")
    add_job(session, 2, 80)  # the same company, no deadline
    know(session, urgent)
    evening = datetime(2027, 1, 4, 21, 30, tzinfo=NEW_YORK).astimezone(UTC)
    plan = suggest(session, evening)
    assert any(b.task.job_id == 2 and b.task.kind == "apply" for b in plan.blocks)
    assert [b.task.title for b in plan.blocks if b.task.kind == "outreach"], plan.unplaced


def test_a_contact_who_changed_company_still_counts_where_you_wrote_to_them(
    session: Session,
) -> None:
    at_home()
    job = add_job(session, 1, 90)
    other = add_job(session, 2, 80, company="Beta")
    ana = know(session, job)
    track(session, job.id, "applied", now=MONDAY - timedelta(days=40))
    application = session.query(Application).one()
    application.updated_at = MONDAY - timedelta(days=40)
    session.commit()
    log_interaction(session, ana.id, "email", "They are reviewing", MONDAY - timedelta(days=5))
    from careerhub.core.people import note_move

    note_move(ana)
    ana.company_id = other.company_id
    session.commit()
    assert mark_ghosted(session, 30, MONDAY) == 0


def test_a_small_budget_goes_to_the_application_before_the_message(session: Session) -> None:
    """90 minutes a week hold the application due Thursday; the message alone would lose it."""
    at_home()
    job = add_job(session, 1, 90, deadline="2027-01-07")
    know(session, job)
    plan = suggest_week(session, Settings(timezone="America/New_York"), 1.5, MONDAY)
    assert "apply" in [b.task.kind for b in plan.blocks], plan.unplaced


def test_a_kept_job_open_until_filled_shows_no_due_day(session: Session) -> None:
    at_home()
    add_job(session, 1, 90, deadline="9999-12-31")
    plan = suggest(session, MONDAY)
    assert [b.task.due for b in plan.blocks] == [None]
    keep_plan(session, plan, MONDAY)
    view = gather_plan(session, MONDAY + timedelta(hours=1))
    assert [b.due for d in view.days for b in d.blocks] == [None]
