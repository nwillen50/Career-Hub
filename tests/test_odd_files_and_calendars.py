"""Odd calendars, contact lists, resumes, postings and form values (CH-351). Invented data only."""

from __future__ import annotations

import re
import signal
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Person
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import apply_filters
from careerhub.modules.jobs.greenhouse import html_to_text
from careerhub.modules.network.alumni import import_alumni
from careerhub.modules.plan.ics import IcsCalendar
from careerhub.profile.documents import latex_to_text
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.files import ProfileFileError
from careerhub.profile.linkedin import import_connections
from careerhub.profile.models import HardConstraints
from careerhub.profile.redact import personal_text
from careerhub.web.app import create_app

NEW_YORK = ZoneInfo("America/New_York")
MONDAY, NEXT_MONDAY = datetime(2027, 1, 4, 5, tzinfo=UTC), datetime(2027, 1, 11, 5, tzinfo=UTC)


@contextmanager
def at_most(seconds: float) -> Iterator[None]:
    """Fail the test, instead of hanging, when the block takes longer."""

    def stop(_signal: int, _frame: FrameType | None) -> None:
        raise AssertionError(f"still working after {seconds} seconds")

    before = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    with session_factory(engine)() as opened:
        yield opened


def calendar(*events: str) -> IcsCalendar:
    whole = "".join(f"BEGIN:VEVENT\n{event}\nEND:VEVENT\n" for event in events)
    text = f"BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:x\n{whole}END:VCALENDAR\n"
    return IcsCalendar(text.replace("\n", "\r\n"), NEW_YORK)


OTHER = "UID:other\nDTSTART:20270106T150000Z\nDTEND:20270106T160000Z"


@pytest.mark.parametrize(
    "event",
    [
        "DTSTART:20270105T200000\nDTEND:20270105T240000",  # "until midnight"
        "DTSTART:20270105T150000Z\nDTEND:2027-01-05T160000Z",
        "DTSTART:20270105T150000Z\nDURATION:1H",
        "DTSTART:20261201T150000Z\nDTEND:20261201T160000Z\n"
        "RRULE:FREQ=WEEKLY;BYDAY=TU;UNTIL=2027-05-01",
        "DTSTART:20261201T150000Z\nDTEND:20261201T160000Z\nRRULE:FREQ=WEEKLY;BYDAY=Tue",
        "DTSTART:20261201T150000Z\nDTEND:20261201T160000Z\nRDATE:2027-01-05T15:00",
    ],
)
def test_an_event_with_an_unreadable_end_or_repeat_is_counted_or_reported(event: str) -> None:
    read = calendar(f"UID:class\n{event}", OTHER)
    busy = read.busy(MONDAY, NEXT_MONDAY)
    assert len(busy) == 2 or read.unread


def test_events_that_share_an_id_are_all_busy() -> None:
    """Timetable exports give each class of a course one UID, without a RECURRENCE-ID."""
    days = ("05", "06", "07")
    read = calendar(
        *(f"UID:cs101\nDTSTART:202701{d}T150000Z\nDTEND:202701{d}T160000Z" for d in days)
    )
    busy = read.busy(MONDAY, NEXT_MONDAY)
    assert len(busy) == 3 or read.unread


def test_an_invitation_with_very_many_repeats_does_not_hang_the_plan() -> None:
    minutes = ",".join(map(str, range(60)))
    with at_most(10):
        calendar(
            f"UID:a\nDTSTART:20000101T000000Z\nDURATION:PT1M\nRRULE:FREQ=HOURLY;BYMINUTE={minutes}"
        ).busy(MONDAY, NEXT_MONDAY)


@pytest.mark.parametrize(
    ("header", "bad", "good", "linkedin"),
    [
        (
            "Name,Company,Title\n",
            'Ada Sample,"Acme,Engineer\n',
            "Bo Example,Beta,Analyst\nCy Invented,Gamma,Chemist\n",
            False,
        ),
        (
            "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n",
            'Ada,Sample,https://www.linkedin.com/in/ada-x,,"Acme,Engineer,01 Jan 2020\n',
            "Bo,Example,https://www.linkedin.com/in/bo-x,,Beta,Analyst,01 Jan 2020\n"
            "Cy,Invented,https://www.linkedin.com/in/cy-x,,Gamma,Chemist,01 Jan 2020\n",
            True,
        ),
    ],
    ids=["alumni", "linkedin"],
)
def test_a_quote_that_is_never_closed_does_not_silently_swallow_the_rest(
    session: Session, tmp_path: Path, header: str, bad: str, good: str, linkedin: bool
) -> None:
    path = tmp_path / "people.csv"
    path.write_text(header + bad + good, encoding="utf-8")
    try:
        if linkedin:
            import_connections(session, path)
        else:
            import_alumni(session, path, group="Sample College")
    except ProfileFileError:
        return  # saying so is fine
    names = set(session.scalars(select(Person.full_name)))
    assert {"Bo Example", "Cy Invented"} <= names


@pytest.mark.parametrize(
    "line",
    [
        r"\href{https://example.com/my%20site}{Robot arm} -- won first prize, Python and C++",
        r"\url{https://example.com/a%20b} Robot arm -- won first prize, Python and C++",
    ],
)
def test_a_percent_sign_in_a_latex_link_does_not_drop_the_line(line: str) -> None:
    """Inside a link "%" is no comment: `hyperref` takes it as it is."""
    text = latex_to_text(line)
    assert "Robot arm" in text and "Python and C++" in text


def test_a_name_with_a_ring_written_as_a_latex_command_is_removed() -> None:
    text = latex_to_text(r"\textbf{Erik \AA berg} -- Software")
    assert "berg" not in personal_text(text, "Erik \u00c5berg")


@pytest.mark.parametrize(
    "content",
    [
        "<dl><dt>Python</dt><dd>5 years</dd></dl>",
        "<section>Python</section><section>5 years</section>",
    ],
)
def test_text_of_two_html_blocks_is_not_joined_into_one_word(content: str) -> None:
    assert html_to_text(content).split() == ["Python", "5", "years"]


def test_a_long_gap_in_a_posting_does_not_stop_the_night(session: Session) -> None:
    job = Job(
        company=Company(name="Acme", name_key="acme"),
        title="Engineer",
        raw_text=f"Master's degree in{' ' * 8000}robotics",
    )
    fields = JobFields(degree_required="master")
    with at_most(10):
        apply_filters(job, fields, HardConstraints(), Eligibility(highest_degree="bachelor"))


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/conversation?job=99999999999999999999", None),
        ("/interactions", "person=%C2%B2&summary=x"),
        ("/jobs/1/undo", "feedback_id=99999999999999999999"),
    ],
)
def test_an_odd_number_in_an_address_or_form_is_no_server_error(
    session: Session, path: str, body: str | None
) -> None:
    app = create_app("t", 8765, lambda: True, session_factory(session.get_bind()))
    web = TestClient(
        app, "http://127.0.0.1:8765", raise_server_exceptions=False, follow_redirects=False
    )
    web.get("/?t=t")
    if body is None:
        assert web.get(path).status_code < 500
        return
    found = re.search(r'name="csrf" value="([^"]+)"', web.get("/conversation").text)
    assert found
    headers = {
        "origin": "http://127.0.0.1:8765",
        "content-type": "application/x-www-form-urlencoded",
    }
    reply = web.post(path, headers=headers, content=f"csrf={found[1]}&{body}")
    assert reply.status_code < 500


def test_a_moved_class_and_a_newer_version_are_not_counted_twice() -> None:
    """Both share the series' UID rightly, so it stays."""
    series = "UID:a\nDTSTART:20270105T150000Z\nDTEND:20270105T160000Z\nRRULE:FREQ=DAILY;COUNT=2"
    moved = (
        "UID:a\nRECURRENCE-ID:20270106T150000Z\nDTSTART:20270106T180000Z\nDTEND:20270106T190000Z"
    )
    assert [b.start.hour for b in calendar(series, moved).busy(MONDAY, NEXT_MONDAY)] == [15, 18]
    old = "UID:b\nSEQUENCE:0\nDTSTART:20270105T150000Z\nDTEND:20270105T160000Z"
    new = "UID:b\nSEQUENCE:1\nDTSTART:20270107T150000Z\nDTEND:20270107T160000Z"
    assert [b.start.day for b in calendar(old, new).busy(MONDAY, NEXT_MONDAY)] == [7]


def test_an_old_event_that_ended_oddly_gives_no_warning() -> None:
    read = calendar("UID:old\nDTSTART:20200105T200000\nDTEND:20200105T240000", OTHER)
    assert len(read.busy(MONDAY, NEXT_MONDAY)) == 1 and not read.unread


def test_an_empty_duration_beside_a_good_end_gives_no_warning() -> None:
    read = calendar("UID:a\nDTSTART:20270105T150000Z\nDTEND:20270105T160000Z\nDURATION:", OTHER)
    assert len(read.busy(MONDAY, NEXT_MONDAY)) == 2 and not read.unread


def test_the_message_names_the_row_with_the_open_quote_and_whole_quotes_are_fine(
    session: Session, tmp_path: Path
) -> None:
    path = tmp_path / "people.csv"
    path.write_text('Name,Company\nBo Example,"Beta,\nInc"\nAda Sample,"Acme\nCy Invented,Gamma\n')
    with pytest.raises(ProfileFileError, match="line 4"):
        import_alumni(session, path, group="Sample College")
    path.write_text('Name,Company\nBo Example,"Beta,\nInc"\nAda "Ace" Sample,Acme\n')
    import_alumni(session, path, group="Sample College")
    assert len(session.scalars(select(Person)).all()) == 2


def test_a_real_latex_comment_is_still_removed() -> None:
    text = latex_to_text(
        "Python % \\href{https://example.com/a%20b}{secret} note\n50\\% faster % old"
    )
    assert text == "Python\n50% faster"


# --- What the second review found in the first version ---
TUESDAY = "UID:cs\nDTSTART:20261201T150000Z\nDTEND:20261201T160000Z\nRRULE:FREQ=WEEKLY"
THURSDAY = "UID:cs\nDTSTART:20261203T170000Z\nDTEND:20261203T180000Z\nRRULE:FREQ=WEEKLY"


def test_a_cancelled_class_of_the_second_series_with_a_shared_id_is_free() -> None:
    off = (
        "UID:cs\nRECURRENCE-ID:20270107T170000Z\nSTATUS:CANCELLED\n"
        "DTSTART:20270107T170000Z\nDTEND:20270107T180000Z"
    )
    assert [b.start.day for b in calendar(TUESDAY, THURSDAY, off).busy(MONDAY, NEXT_MONDAY)] == [5]


def test_an_edited_class_with_a_shared_id_does_not_hide_another() -> None:
    read = calendar(TUESDAY, f"{THURSDAY}\nSEQUENCE:1")
    assert len(read.busy(MONDAY, NEXT_MONDAY)) == 2 or read.unread


def test_an_open_quote_after_a_quote_inside_a_cell_is_reported(
    session: Session, tmp_path: Path
) -> None:
    path = tmp_path / "people.csv"
    path.write_text(
        'Name,Company\n"Ada "Ace" Sample",Acme\n'
        'Dee Made,"Beta\nBo Example,Gamma\nCy Invented,Delta\n'
    )
    try:
        import_alumni(session, path, group="Sample College")
    except ProfileFileError:
        return
    assert "Cy Invented" in set(session.scalars(select(Person.full_name)))


def test_an_open_quote_in_the_last_cell_loses_nothing_so_the_file_is_read(
    session: Session, tmp_path: Path
) -> None:
    path = tmp_path / "people.csv"
    path.write_text('Name,Company\nBo Example,Beta\nAda Sample,"Acme\n')
    import_alumni(session, path, group="Sample College")
    assert len(session.scalars(select(Person)).all()) == 2


def test_a_moved_class_of_the_second_series_with_a_shared_id_counts_once() -> None:
    moved = "UID:cs\nRECURRENCE-ID:20270107T170000Z\nDTSTART:20270108T170000Z\nDURATION:PT1H"
    busy = calendar(TUESDAY, THURSDAY, moved).busy(MONDAY, NEXT_MONDAY)
    assert [b.start.day for b in busy] == [5, 8]
