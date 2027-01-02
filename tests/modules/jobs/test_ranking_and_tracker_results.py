"""What Today, the Tracker, the CSV and warm paths show: gaps found by breaking the code.

Invented data only.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Company, Feedback, Job, Person, Source
from careerhub.core.people import note_move
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.attention import attention_state
from careerhub.modules.jobs.applications import (
    TrackerRow,
    export_csv,
    mark_ghosted,
    set_follow_up,
    set_next_step,
    track,
    tracker_rows,
)
from careerhub.modules.jobs.explore import choose
from careerhub.modules.jobs.reactions import applied_job_ids
from careerhub.modules.jobs.scoring import ScoreAnswer, combine, ranked_jobs, why_moved
from careerhub.modules.network import warm_paths
from careerhub.modules.network.interactions import log_interaction
from careerhub.modules.network.paths import find_company
from careerhub.modules.network.schools import same_school
from careerhub.profile.rubric import Rubric
from careerhub.web.browse_view import BrowseQuery, gather_browse
from careerhub.web.people_view import gather_contacts, gather_interactions
from careerhub.web.today import gather_today
from careerhub.web.tracker_view import TrackerQuery, follow_up_from_text, gather_tracker

NOW = datetime(2026, 10, 21, 13, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "settings.json").write_text(json.dumps({"timezone": "America/New_York"}))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    db = session_factory(engine)()
    db.add(Source(kind="greenhouse", name="s", url="u", status="approved"))
    db.commit()
    return db


def add_job(
    db: Session,
    number: int,
    score: float,
    company: str = "Acme",
    seen: datetime = NOW,
    **fields: str,
) -> Job:
    firm = db.query(Company).filter_by(name=company).first() or Company(
        name=company, name_key=company.lower()
    )
    job = Job(
        company=firm, source_id=1, external_id=str(number), title=f"Role {number}",
        url=f"https://example.com/{number}", dedupe_key=f"k{number}",
        first_seen_at=seen, last_seen_at=seen, structured_fields={"fields": fields},
    )  # fmt: skip
    db.add(job)
    db.flush()
    db.add(Assessment(job_id=job.id, filter_passed=True, fit_score=score))
    db.commit()
    return job


@pytest.mark.parametrize(("due", "first"), [("2026-10-28", 2), ("2026-10-29", 1)])
def test_a_deadline_counts_as_close_up_to_and_with_the_last_day(
    session: Session, due: str, first: int
) -> None:
    add_job(session, 1, 80)
    job = add_job(session, 2, 78, deadline=due)
    ranked = ranked_jobs(session, urgent_within_days=7, urgency_bonus=5, now=NOW)
    assert ranked[0][0].external_id == str(first)
    # the card gives the reason exactly when the order has it
    reasons = why_moved(job, NOW, urgent_within_days=7, urgency_bonus=5)
    assert bool(reasons) is (first == 2)


@pytest.mark.parametrize(("days", "old"), [(21, False), (22, True)])
def test_old_begins_the_day_after_the_limit_in_the_order_and_in_the_reason(
    session: Session, days: int, old: bool
) -> None:
    job = add_job(session, 1, 80, seen=NOW - days * DAY)
    add_job(session, 2, 78)
    ranked = ranked_jobs(session, stale_after_days=21, stale_penalty=5, now=NOW)
    assert (ranked[0][0].external_id == "2") is old
    assert bool(why_moved(job, NOW, stale_after_days=21, stale_penalty=5)) is old


def test_the_score_keeps_one_decimal() -> None:
    rubric = Rubric.model_validate(
        {"version": 1, "criteria": [{"name": n, "weight": 1, "description": "x"} for n in "ABC"]}
    )
    answer = ScoreAnswer.model_validate(
        {"criteria": [{"name": n, "score": s} for n, s in (("A", 8), ("B", 8), ("C", 9))],
         "explanation": "Fits."}
    )  # fmt: skip
    assert combine(rubric, answer) == 83.3


def test_a_pick_may_score_exactly_the_minimum(session: Session) -> None:
    for number in range(5):
        add_job(session, number, 90, "Usual", role_focus="robotics")
    pick = add_job(session, 9, 55, "Other", role_focus="oceanography")
    assert [job.id for job, _ in choose(session, [], 1, 55)] == [pick.id]
    assert choose(session, [], 1, 55.5) == []


def test_a_field_you_also_liked_is_not_ruled_out_by_one_no(session: Session) -> None:
    for number in range(5):
        add_job(session, number, 90, "Usual", role_focus="robotics")
    yes = add_job(session, 6, 30, "Liked", role_focus="oceanography")
    no = add_job(session, 7, 30, "Refused", role_focus="oceanography")
    session.add(Feedback(job_id=yes.id, reaction="interested"))
    session.add(Feedback(job_id=no.id, reaction="not_interested", reason="field"))
    session.commit()
    pick = add_job(session, 9, 70, "Other", role_focus="oceanography")
    assert [job.id for job, _ in choose(session, [], 1, 55)] == [pick.id]


def test_a_follow_up_is_due_all_day_also_before_its_hour(session: Session) -> None:
    """At 7:00, before the 8:00 that is saved with the date, and not yet the evening before."""
    application = track(session, add_job(session, 1, 80).id, "applied", now=NOW)
    set_follow_up(session, application.id, datetime(2026, 10, 22, 12, tzinfo=UTC))
    early = datetime(2026, 10, 22, 11, tzinfo=UTC)
    assert len(tracker_rows(session, "followups_due", now=early)) == 1
    evening = datetime(2026, 10, 22, 2, tzinfo=UTC)  # 22:00 on the 21st in New York
    assert tracker_rows(session, "followups_due", now=evening) == []


def test_no_reply_begins_after_ten_days(session: Session) -> None:
    track(session, add_job(session, 1, 80).id, "applied", now=NOW)
    assert len(tracker_rows(session, "applied_no_reply", now=NOW + 10 * DAY)) == 1
    assert tracker_rows(session, "applied_no_reply", now=NOW + 10 * DAY - DAY / 24) == []


def test_a_recent_application_is_not_ghosted_whatever_its_row_says(session: Session) -> None:
    application = track(session, add_job(session, 1, 80).id, "applied", now=NOW - 5 * DAY)
    application.updated_at = NOW - 60 * DAY
    session.commit()
    assert mark_ghosted(session, 30, NOW) == 0
    assert mark_ghosted(session, 30, NOW + 26 * DAY) == 1


@pytest.mark.parametrize("sign", ["=", "+", "-", "@"])
def test_no_cell_of_the_csv_starts_a_formula(sign: str) -> None:
    text = f"{sign}1+1"
    row = TrackerRow(1, 1, text, text, "applied", None, None, text, None)
    _, cells = csv.reader(io.StringIO(export_csv([row])))
    assert [cells[0], cells[1], cells[5]] == [f"'{text}"] * 3


def test_a_note_does_not_hide_a_job_that_waits_over_a_week(session: Session) -> None:
    application = track(session, add_job(session, 1, 80).id, "interested")
    application.created_at = application.updated_at = NOW - 8 * DAY
    session.commit()
    set_next_step(session, application.id, "ask Ann")
    track(session, application.job_id, "reached_out", now=NOW)
    track(session, application.job_id, "interested", now=NOW)
    assert len(tracker_rows(session, "interested_stale", now=NOW)) == 1


def test_the_internship_penalty_is_ten_points_for_each_of_its_points(session: Session) -> None:
    add_job(session, 1, 80, level="internship")
    add_job(session, 2, 71)
    assert ranked_jobs(session, internship_penalty=0.8, now=NOW)[0][0].external_id == "1"
    assert ranked_jobs(session, internship_penalty=1, now=NOW)[0][0].external_id == "2"


def test_a_follow_up_planned_for_today_keeps_an_application_from_ghosted(session: Session) -> None:
    application = track(session, add_job(session, 1, 80).id, "applied", now=NOW - 60 * DAY)
    application.follow_up_due = NOW - timedelta(hours=1)
    application.updated_at = NOW - 60 * DAY
    session.commit()
    assert mark_ghosted(session, 30, NOW) == 0
    assert mark_ghosted(session, 30, NOW + DAY) == 1


def test_follow_ups_with_people_and_on_applications_are_in_one_order(session: Session) -> None:
    job = add_job(session, 1, 80)
    person = Person(full_name="Ann Example", company_id=job.company_id)
    session.add(person)
    session.commit()
    log_interaction(session, person.id, "email", follow_up_due=NOW - DAY)
    application = track(session, job.id, "applied", now=NOW - 9 * DAY)
    set_follow_up(session, application.id, NOW - 3 * DAY)
    found = gather_today(session, NOW).follow_ups
    assert [(item.kind, item.overdue_days) for item in found] == [("application", 3), ("person", 1)]


def people_due(session: Session, days: list[int]) -> None:
    """Log a contact with a person for each number of days its follow-up is late."""
    person = Person(full_name="Ann Example")
    session.add(person)
    session.commit()
    for late in days:
        when = NOW - late * DAY
        log_interaction(session, person.id, "email", str(late), when - DAY, when)


def test_the_count_and_the_words_for_follow_ups_that_are_not_shown(session: Session) -> None:
    """Today shows five; the other ones are counted, and called late only if all of them are."""
    people_due(session, [9, 8, 7, 6, 5, 4, 0])
    found = gather_today(session, NOW)
    assert (len(found.follow_ups), found.more_overdue, found.all_overdue) == (5, 2, False)
    assert found.more_applications == 0
    assert attention_state(session, NOW).follow_ups_due == 7
    application = track(session, add_job(session, 1, 80).id, "applied", now=NOW - 9 * DAY)
    set_follow_up(session, application.id, NOW - 3 * DAY)
    found = gather_today(session, NOW)
    assert (found.more_overdue, found.more_applications) == (3, 1)


def test_deadlines_are_listed_by_day(session: Session) -> None:
    for number, due in enumerate(("2026-10-26", "2026-10-22", "2026-10-24")):
        add_job(session, number, 90 - number, deadline=due)
    found = [item.when.day for item in gather_today(session, NOW).deadlines]
    assert found == [22, 24, 26]


def test_due_today_is_marked_in_the_tracker_and_in_interactions(session: Session) -> None:
    people_due(session, [1, 0, -1])
    marks = {item.summary: item.overdue for item in gather_interactions(session, NOW)}
    assert marks == {"1": True, "0": True, "-1": False}
    for number, late in enumerate((1, 0, -1)):
        application = track(session, add_job(session, number, 80).id, "applied", now=NOW)
        set_follow_up(session, application.id, NOW - late * DAY)
    rows = gather_tracker(session, TrackerQuery(sort="follow_up"), NOW)
    assert [row.overdue for row in rows] == [True, True, False]


def test_a_year_typed_wrong_is_refused(session: Session) -> None:
    for text in ("0027-01-05", "1027-01-05", "1999-12-31"):
        with pytest.raises(ValueError, match="year"):
            follow_up_from_text(text)


def test_someone_in_talent_counts_as_a_recruiter(session: Session) -> None:
    company = add_job(session, 1, 80).company_id
    session.add(Person(full_name="Ann Example", title="Talent Partner", company_id=company))
    session.commit()
    (path,) = warm_paths(session, company, now=NOW, schools=[])
    assert (path.strength, path.reasons) == (1, ["recruiter"])


def test_withdrawn_before_applying_is_no_application(session: Session) -> None:
    before, after = add_job(session, 1, 80), add_job(session, 2, 80)
    track(session, before.id, "interested")
    track(session, before.id, "withdrawn")
    track(session, after.id, "applied")
    track(session, after.id, "withdrawn")
    assert applied_job_ids(session) == {after.id}


def test_a_contact_at_the_old_company_still_answers_the_application(session: Session) -> None:
    job = add_job(session, 1, 80)
    other = add_job(session, 2, 80, "Beta")
    track(session, job.id, "applied", now=NOW - 12 * DAY)
    person = Person(full_name="Ann Example", company_id=job.company_id)
    session.add(person)
    session.commit()
    log_interaction(session, person.id, "call", occurred_at=NOW - 3 * DAY)
    note_move(person)
    person.company_id = other.company_id
    session.commit()
    assert tracker_rows(session, "applied_no_reply", now=NOW) == []


@pytest.mark.parametrize("place", ["Portland", "Richmond", "Charleston", "Dayton"])
def test_two_schools_named_after_one_place_are_not_the_same_school(place: str) -> None:
    mine = [f"{place} University"]
    assert same_school([f"University of {place}"], mine) is None
    assert same_school([f"{place} Univ."], mine) == f"{place} Univ."


def test_two_different_notes_in_a_row_are_two_contacts(session: Session) -> None:
    person = Person(full_name="Ann Example")
    session.add(person)
    session.commit()
    for note in ("asked about the team", "asked about the team", "sent my resume"):
        log_interaction(session, person.id, "email", note)
    found = [item.summary for item in gather_interactions(session, NOW)]
    assert found == ["sent my resume", "asked about the team"]


def test_of_equal_scores_the_newest_posting_comes_first(session: Session) -> None:
    add_job(session, 1, 80, seen=NOW - 9 * DAY)
    add_job(session, 2, 80, seen=NOW - DAY)
    assert [job.external_id for job, _ in ranked_jobs(session, now=NOW)] == ["2", "1"]


@pytest.mark.parametrize(("days", "points"), [(364, 1), (366, 0)])
def test_a_contact_within_a_year_counts_and_its_day_is_shown(
    session: Session, days: int, points: int
) -> None:
    person = Person(full_name="Ann Example", company_id=add_job(session, 1, 80).company_id)
    session.add(person)
    session.commit()
    log_interaction(session, person.id, "call", occurred_at=NOW - days * DAY)
    (path,) = warm_paths(session, 1, now=NOW, schools=[])
    assert path.strength == points
    assert path.reasons == ([f"last contact {days} days ago"] if points else [])
    assert gather_contacts(session)[0].last_contact == str((NOW - days * DAY).date())


def test_of_people_with_equal_points_one_from_your_school_system_comes_first(
    session: Session,
) -> None:
    company = add_job(session, 1, 80).company_id
    session.add(Person(full_name="Abe Example", company_id=company))
    session.add(Person(full_name="Zoe Example", company_id=company, schools=["UMass Boston"]))
    session.commit()
    found = warm_paths(session, company, now=NOW, schools=["UMass Amherst"])
    assert [(path.name, path.strength) for path in found] == [
        ("Zoe Example", 0),
        ("Abe Example", 0),
    ]


def test_a_company_name_that_fits_two_finds_neither(session: Session) -> None:
    add_job(session, 1, 80, "Acme Robotics")
    add_job(session, 2, 80, "Acme Foods")
    assert find_company(session, "Acme") is None
    found = find_company(session, "Acme Foods")
    assert found is not None and found.name == "Acme Foods"


def test_short_letters_of_several_schools_match_none_of_them() -> None:
    assert same_school(["PSU"], ["PSU"]) is None
    assert same_school(["PSU"], ["PSU"], {"Penn State": ["PSU"]}) == "PSU"


def test_browse_by_deadline_has_one_that_ends_today_first(session: Session) -> None:
    """Also in the evening, when it is already tomorrow in UTC."""
    evening = datetime(2026, 10, 22, 2, tzinfo=UTC)  # 22:00 on the 21st in New York
    for number, due in enumerate(("2026-10-20", "2026-10-22", "2026-10-21")):
        add_job(session, number, 80, deadline=due)
    cards = gather_browse(session, BrowseQuery(sort="deadline"), evening).cards
    assert [card.entry.title for card in cards] == ["Role 2", "Role 1", "Role 0"]


def test_browse_by_company_has_the_best_job_of_each_company_first(session: Session) -> None:
    for number, (score, company) in enumerate(((60, "Beta"), (90, "Beta"), (70, "Acme"))):
        add_job(session, number, score, company)
    cards = gather_browse(session, BrowseQuery(sort="company"), NOW).cards
    assert [card.entry.score for card in cards] == [70, 90, 60]
