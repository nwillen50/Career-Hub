"""Pages stay quick and complete once much has built up (CH-331). Made-up data."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
import test_contacts_tabs
from sqlalchemy import event
from sqlalchemy.orm import Session
from test_contacts_tabs import web
from test_today import add_job

from careerhub.core.models import Interaction, Job, Person, Source, utcnow
from careerhub.modules.jobs.reactions import react
from careerhub.modules.jobs.store import NormalizedJob, store_jobs
from careerhub.web.today import gather_today

session = test_contacts_tabs.session


def _contacts(session: Session, waiting: int, newer: int) -> list[Interaction]:
    """Log `waiting` old contacts with a follow-up that is due, then `newer` ones without."""
    person = Person(full_name="Ada Example")
    session.add(person)
    session.flush()
    now = utcnow()
    old = [
        Interaction(
            person_id=person.id,
            occurred_at=now - timedelta(days=60),
            channel="call",
            follow_up_due=now - timedelta(days=2),
        )
        for _ in range(waiting)
    ]
    session.add_all(old)
    session.add_all(
        Interaction(
            person_id=person.id, channel="email", occurred_at=now - timedelta(days=1, minutes=n)
        )
        for n in range(newer)
    )
    session.commit()
    return old


def test_a_due_follow_up_can_be_finished_after_a_hundred_newer_contacts(session: Session) -> None:
    old = _contacts(session, 6, 130)
    client = web(session)
    assert "+1 more overdue" in client.get("/today").text
    page = client.get("/interactions").text
    assert all(f'id="done-{contact.id}"' in page for contact in old)
    assert "30 older contacts are not shown" in page


def test_the_page_says_nothing_of_older_contacts_when_all_are_shown(session: Session) -> None:
    _contacts(session, 1, 5)
    assert "not shown" not in web(session).get("/interactions").text


def _plans(session: Session, action: Any) -> list[str]:
    """Run `action` and return how SQLite reads the job table for each of its queries."""
    asked: list[tuple[str, Any]] = []

    def note(_c: Any, _cursor: Any, statement: str, values: Any, *_: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            asked.append((statement, values))

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", note)
    try:
        action()
    finally:
        event.remove(engine, "before_cursor_execute", note)
    connection = session.connection()
    return [
        f"{row[3]} <- {statement}"
        for statement, values in asked
        for row in connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", values)
        if " job" in row[3]
    ]


def test_finding_the_other_postings_of_a_job_reads_no_posting_text(session: Session) -> None:
    for number in range(1, 4):
        add_job(session, number, 90 - number)
    react(session, session.query(Job).first().id, "interested")  # type: ignore[union-attr]
    plans = _plans(session, lambda: gather_today(session))
    asked = [plan for plan in plans if "job.last_seen_at" in plan and "raw_text" not in plan]
    same_job = [plan for plan in asked if "PRIMARY KEY" not in plan]  # a job by its id is quick
    assert same_job and all("COVERING INDEX ix_job_same_job" in plan for plan in same_job)


@pytest.mark.parametrize("known", [0, 1])
def test_a_board_does_not_read_every_job_for_the_ones_you_added(
    session: Session, known: int
) -> None:
    board = Source(kind="greenhouse", name="Acme", url="https://acme.example", status="approved")
    session.add(board)
    if known:
        session.add(Source(kind="manual", name="By hand", url="manual://", status="approved"))
    session.commit()
    jobs = [NormalizedJob("Acme", "1", "Engineer", "https://acme.example/1", "Boston", "Build.")]
    plans = _plans(session, lambda: store_jobs(session, board, jobs))
    assert not [plan for plan in plans if "ix_job_duplicate_of_id" in plan and "IS NULL" in plan]
