"""Schools as people write them, and advice that fits the day (CH-322)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from careerhub.core.migrate import _config, migrate
from careerhub.core.models import Application, Assessment, Company, Job, Person, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.settings import Settings
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.applications import mark_ghosted
from careerhub.modules.network import import_alumni, warm_paths
from careerhub.modules.network.schools import same_school
from careerhub.modules.plan.ics import IcsCalendar
from careerhub.modules.plan.suggest import suggest_week
from careerhub.profile.linkedin import import_connections

BOSTON = ZoneInfo("America/New_York")


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile" / "profile.md").write_text(
        "---\nname: Robin Sample\neducation:\n"
        "  - {school: Boston University, degree: BS, graduation: 2027-05-01}\n---\n"
    )
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    with session_factory(engine)() as opened:
        yield opened


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("Boston University (BU)", "Boston University"),
        ("Boston University, College of Engineering", "BU"),
        ("Boston University Questrom School of Business", "Boston Univ."),
        ("Boston University School of Law", "Boston University"),
        ("BU", "Boston Univ."),
        ("Harvard College", "Harvard University"),
        ("Harvard Law School", "Harvard University"),
        ("Massachusetts Institute of Technology (MIT)", "MIT"),
        ("MIT Sloan School of Management", "MIT"),
        ("Northeastern University, Boston, MA", "Northeastern University"),
        ("Cornell University, Ithaca, NY", "Cornell University"),
        ("Pennsylvania State University, University Park, PA", "Penn State"),
        ("Ohio State University, Columbus, OH", "Ohio State"),
        ("Northeastern Univ.", "NEU"),
        ("University of Massachusetts at Amherst", "UMass"),
        ("Simmons College", "Simmons University"),
        ("Texas A&M University School of Law", "Texas A&M University"),
        ("Rutgers Graduate School of Education", "Rutgers University"),
        ("UCLA Anderson School of Management", "UCLA"),
        ("University of Southern California Marshall School of Business", "Southern California"),
        ("Michigan State University Broad College of Business", "Michigan State University"),
        ("Michigan State University, East Lansing, MI", "Michigan State University"),
        ("Tufts School of Engineering", "Tufts University"),
    ],
)
def test_one_school_written_two_ways(one: str, two: str) -> None:
    assert same_school([one], [two]) and same_school([two], [one])


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("Boston College", "Boston University"),
        ("Boston College Law School", "Boston University"),
        ("Northeastern Illinois University College of Business", "Northeastern University"),
        ("Illinois College of Optometry", "University of Illinois Urbana-Champaign"),
        ("Columbia College Chicago", "Columbia University"),
        ("Columbia College of Missouri", "Columbia University"),
        ("University of Texas School of Law", "University of Texas at Dallas"),
        ("Penn State Behrend School of Business", "Penn State"),
        ("University of Michigan, Dearborn, MI", "University of Michigan"),
        ("University of Massachusetts, Boston, MA", "University of Massachusetts Amherst"),
        ("Texas A&M University, Kingsville, TX", "Texas A&M University"),
        ("Indiana University (Kokomo)", "Indiana University"),
        ("University of South Carolina, Aiken, SC", "University of South Carolina"),
        ("Albany Law School", "University at Albany"),
        ("Simmons College of Kentucky", "Simmons University"),
        ("Southern California College of Optometry", "University of Southern California"),
        ("Texas A&M University-Commerce College of Business", "Texas A&M University"),
        ("Texas A&M University-Corpus Christi College of Nursing", "Texas A&M University"),
        ("Rutgers Newark School of Law", "Rutgers University"),
        ("Penn State Abington College of Business", "Penn State"),
        ("Penn College of Technology", "University of Pennsylvania"),
    ],
)
def test_two_schools_stay_two(one: str, two: str) -> None:
    assert not same_school([one], [two]) and not same_school([two], [one])


def _company(session: Session, name: str = "Acme") -> Company:
    company = Company(name=name, name_key=name.lower())
    session.add(company)
    session.flush()
    return company


def _job(session: Session, company: Company, number: int, deadline: str | None = None) -> Job:
    source = session.scalars(select(Source)).first()
    if source is None:
        source = Source(kind="greenhouse", name="g", url="https://g.example")
        session.add(source)
        session.flush()
    now = datetime(2026, 11, 1, tzinfo=UTC)
    job = Job(
        company_id=company.id,
        source_id=source.id,
        external_id=str(number),
        title=f"Analyst {number}",
        url=f"https://example.com/{number}",
        dedupe_key=str(number),
        first_seen_at=now,
        last_seen_at=now,
        structured_fields={"fields": {"deadline": deadline}},
    )
    session.add(job)
    session.flush()
    session.add(Assessment(job_id=job.id, filter_passed=True, fit_score=90 - number))
    session.commit()
    return job


def test_an_application_is_not_ghosted_on_the_day_of_its_follow_up(session: Session) -> None:
    job = _job(session, _company(session), 1)
    due = datetime(2026, 11, 2, tzinfo=BOSTON).astimezone(UTC)
    application = Application(job_id=job.id, status="applied", follow_up_due=due)
    application.applied_at = datetime(2026, 9, 1, tzinfo=UTC)
    session.add(application)
    session.commit()
    session.execute(text("UPDATE application SET updated_at = '2026-09-01 00:00:00.000000'"))
    session.commit()
    for hour in (2, 23):  # the night run, and late that evening, when UTC has the next day
        now = datetime(2026, 11, 2, hour, tzinfo=BOSTON).astimezone(UTC)
        assert mark_ghosted(session, 30, now) == 0
    after = datetime(2026, 11, 3, 2, tzinfo=BOSTON).astimezone(UTC)
    assert mark_ghosted(session, 30, after) == 1


def test_you_are_not_told_to_message_yourself(session: Session) -> None:
    company = _company(session)
    for name, how, schools in (
        ("Robin J. Sample", "alumni: Robotics Club", None),
        ("Robin Sample", None, ["BU"]),
        ("Robin Sample", None, ["Example College"]),  # someone else with your name
        ("Robin Other", "alumni: Robotics Club", None),
    ):
        session.add(Person(full_name=name, company_id=company.id, how_known=how, schools=schools))
    session.commit()
    found = warm_paths(session, company.id, limit=9)
    assert sorted((p.name, bool(p.strength)) for p in found) == [
        ("Robin Other", True),
        ("Robin Sample", False),
    ]


def test_a_contact_with_your_name_is_still_suggested(session: Session) -> None:
    company = _company(session)
    club = "alumni: Robotics Club"
    session.add_all(
        [
            Person(full_name="Robin Sample Jr.", company=company, how_known=club),
            Person(full_name="Robin Sample Lopez", company=company, how_known=club),
            Person(full_name="Robin Sample", company=company, how_known=f"my father; {club}"),
            Person(
                full_name="Robin Sample", company=company, how_known=club, notes="class year: 1998"
            ),
            Person(
                full_name="Robin Sample", company=company, how_known=club, linkedin_connected=True
            ),
        ]
    )
    session.commit()
    assert len(warm_paths(session, company.id, limit=9)) == 5


def test_a_linkedin_connection_counts_whichever_list_came_first(
    session: Session, tmp_path: Path
) -> None:
    company = _company(session)
    for name in ("Abe Poe", "Zoe Orr"):
        how = "alumni: Example College"
        person = Person(full_name=name, company_id=company.id, origin="alumni_list", how_known=how)
        session.add(person)
    session.commit()
    path = tmp_path / "Connections.csv"
    header = "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
    path.write_text(header + "Zoe,Orr,https://www.linkedin.com/in/zoe,,Acme,Lead,01 Nov 2026\n")
    import_connections(session, path)
    best = warm_paths(session, company.id)[0]
    assert best.name == "Zoe Orr" and "LinkedIn connection" in best.reasons


def test_the_upgrade_keeps_the_connections_you_had(tmp_path: Path) -> None:
    from alembic import command

    engine = open_engine(tmp_path / "old.db", new_database_key())
    config = _config()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "c316a0de0001")
        for name, origin in (("Ada", "linkedin_export"), ("Bo", "alumni_list")):
            connection.exec_driver_sql(
                "INSERT INTO person (full_name, origin, created_at, updated_at) "
                "VALUES (?, ?, '2026-10-01 00:00:00.000000', '2026-10-01 00:00:00.000000')",
                (name, origin),
            )
    migrate(engine)
    with session_factory(engine)() as opened:
        found = {p.full_name: p.linkedin_connected for p in opened.scalars(select(Person))}
    assert found == {"Ada": True, "Bo": False}


@pytest.mark.parametrize(
    ("start", "until", "classes"),
    [
        ("DTSTART;TZID=America/New_York:20261202T100000", "20261209", 2),
        ("DTSTART;TZID=America/New_York:20261202T100000", "20261209T100000", 2),
        ("DTSTART;TZID=America/New_York:20261202T100000", "20261210T045959Z", 2),
        ("DTSTART:20261202T100000", "20261209", 2),
        ("DTSTART:20261202T150000Z", "20261209", 2),
        ("DTSTART:20261203T000000Z", "20261209", 2),  # 7 p.m. on December 2 in Boston
        ("DTSTART;TZID=America/New_York:20261202T100000", "20261208", 1),
        ("DTSTART;VALUE=DATE:20261202", "20261209", 2),
    ],
)
def test_the_last_class_of_the_term_counts(start: str, until: str, classes: int) -> None:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:x", "BEGIN:VEVENT", "UID:1", start]
    if "VALUE=DATE" not in start:
        lines.append("DURATION:PT90M")
    lines += [f"RRULE:FREQ=WEEKLY;UNTIL={until}", "END:VEVENT", "END:VCALENDAR", ""]
    calendar = IcsCalendar("\r\n".join(lines), BOSTON)
    found = calendar.busy(datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 20, tzinfo=UTC))
    assert len(found) == classes


def test_in_the_evening_jobs_that_close_today_leave_room_for_others(session: Session) -> None:
    today = date(2026, 11, 4)
    company = _company(session)
    for number in range(1, 5):
        _job(session, company, number, today.isoformat())
    for number in range(5, 9):
        _job(session, company, number)
    evening = datetime(2026, 11, 4, 20, tzinfo=BOSTON).astimezone(UTC)
    plan = suggest_week(session, Settings(), 6.0, evening)
    assert len(plan.blocks) == 4 and plan.planned_minutes == 360
    late = [missed.task.title for missed in plan.unplaced]
    assert late == [f"Apply: Analyst {n} at Acme" for n in range(1, 5)]
    morning = suggest_week(session, Settings(), 6.0, evening - timedelta(hours=11))
    assert any("Analyst 1 " in block.task.title for block in morning.blocks)


@pytest.mark.parametrize(("year", "is_you"), [("'27", True), ("5/1/27", True), ("'98", False)])
def test_a_two_digit_class_year_tells_you_from_a_namesake(
    session: Session, tmp_path: Path, year: str, is_you: bool
) -> None:
    path = tmp_path / "club.csv"
    path.write_text(f"Name,Company,Class Year\nRobin Sample,Acme,{year}\n")
    import_alumni(session, path, "BU Club")
    acme = session.scalars(select(Company)).one()
    assert (warm_paths(session, acme.id) == []) is is_you
