"""Defects found by breaking the code: boards, alumni lists, calendars and GPAs. Made-up data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.cli import _sources_add
from careerhub.core.migrate import migrate
from careerhub.core.models import Person, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.find_boards import candidate_tokens, find_boards
from careerhub.modules.jobs.targets import Target
from careerhub.modules.network import import_alumni
from careerhub.modules.plan.ics import IcsCalendar
from careerhub.profile.extract import ProfileFacts

NEW_YORK = ZoneInfo("America/New_York")


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def test_a_company_with_an_accent_gets_its_own_board(session: Session) -> None:
    """ "Café Robotics" was looked for as "caf", and took the board of a charity called CAF."""
    boards = {
        "caf": "Join CAF, the charity",
        "caferobotics": "Café Robotics builds baristas",
    }

    def reply(request: httpx.Request) -> httpx.Response:
        text = boards.get(request.url.path.split("/")[-1])
        if "ashby" not in request.url.host or text is None:
            return httpx.Response(404)
        return httpx.Response(200, json={"jobs": [{"id": "1", "descriptionPlain": text}]})

    target = Target(name="Café Robotics", enabled=True)
    client = httpx.Client(transport=httpx.MockTransport(reply))
    find_boards(session, [target], client, sleep=lambda seconds: None)
    assert target.board == "caferobotics"
    assert candidate_tokens("Ørsted") == ["orsted", "orstedhq"]


@pytest.mark.parametrize("address", ["jobs.eu.lever.co/acme", "https://jobs.eu.lever.co./acme"])
def test_a_european_board_is_known_however_its_address_is_typed(
    session: Session, address: str
) -> None:
    """Without https:// the board was saved as an American one, and every night failed with 404."""
    assert _sources_add(session, "lever", "Acme", address) == 0
    source = session.scalars(select(Source)).one()
    assert source.config == {"board": "acme", "region": "eu"}
    assert source.url.startswith("https://")


def test_na_in_an_alumni_list_says_nothing(session: Session, tmp_path: Path) -> None:
    """ "N/A" under Club hid the group you gave, and was shown as a title and a school."""
    path = tmp_path / "list.csv"
    path.write_text(
        "Name,Employer,Title,Club,School,Class Year\n"
        "Ada Sample,Acme,N/A,N/A,N/A,N/A\nN/A,Acme,Engineer,Chess,,1998\n"
    )
    report = import_alumni(session, path, "Northfield College")
    ada = session.scalars(select(Person)).one()
    assert ada.how_known == "alumni: Northfield College"
    assert (ada.title, ada.schools, ada.notes) == (None, None, None)
    assert (report.skipped, report.skipped_for) == (1, ("name",))


def test_an_all_day_event_that_ends_on_its_own_day_takes_that_day() -> None:
    """It was taken for an event of no length: the day was planned, and nothing was said."""
    calendar = IcsCalendar(
        "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:x\nBEGIN:VEVENT\nUID:1\n"
        "DTSTART;VALUE=DATE:20270106\nDTEND;VALUE=DATE:20270106\nRRULE:FREQ=WEEKLY\n"
        "END:VEVENT\nEND:VCALENDAR\n",
        NEW_YORK,
    )
    day = datetime(2027, 1, 13, tzinfo=NEW_YORK).astimezone(UTC)
    (busy,) = calendar.busy(day - timedelta(days=2), day + timedelta(days=2))
    assert (busy.start, busy.end) == (day, day + timedelta(days=1))


def test_a_grade_on_another_scale_is_never_taken_for_a_gpa() -> None:
    """A Swiss 4.5 out of 6 was read as a GPA of 4.5."""
    assert ProfileFacts.model_validate({"gpa": "4.5/6.0"}).gpa is None
    assert ProfileFacts.model_validate({"gpa": "4.5 out of 10"}).gpa is None
    assert ProfileFacts.model_validate({"gpa": "3.87/4.00"}).gpa == 3.87
    assert ProfileFacts.model_validate({"gpa": "3.87 out of 4"}).gpa == 3.87
