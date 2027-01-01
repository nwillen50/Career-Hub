"""Odd replies, damaged files and old pages end in a plain message, not a hang or a 500 (CH-365).

Invented data and local transports only. Nothing here reaches a network.
"""

from __future__ import annotations

import gzip
import io
import re
import signal
import time
import traceback
import tracemalloc
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

import httpx
import openpyxl
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Person, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import careers_page
from careerhub.modules.jobs.find_boards import find_boards
from careerhub.modules.jobs.greenhouse import ingest_greenhouse
from careerhub.modules.jobs.ingest import FetchError
from careerhub.modules.jobs.targets import Target
from careerhub.modules.network.layouts import read_table
from careerhub.modules.plan.ics import IcsCalendar
from careerhub.modules.proposals import PreferenceChange, propose
from careerhub.profile.files import load_preferences, preferences_path
from careerhub.web.app import create_app

PORT = 8765
NOW = datetime(2027, 1, 4, tzinfo=UTC)
#: Valid JSON, but deeper than Python can read.
DEEP = '{"jobs": ' + "[" * 200_000 + "]" * 200_000 + "}"


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data" / "profile").mkdir(parents=True)
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def answers(body: str) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body)))


def browser(session: Session, board: Callable[[], httpx.Client] | None = None) -> TestClient:
    """The app as a browser sees it: a server error is a 500 page, not an exception."""
    app = create_app(
        "t", PORT, lambda: True, session_factory(session.get_bind()),
        track_client=board or (lambda: answers("{}")),
    )  # fmt: skip
    client = TestClient(
        app,
        base_url=f"http://127.0.0.1:{PORT}",
        follow_redirects=False,
        raise_server_exceptions=False,
    )
    client.get("/?t=t")
    return client


def press(client: TestClient, path: str, **fields: str) -> httpx.Response:
    found = re.search(r'name="csrf" value="([^"]+)"', client.get("/add-job").text)
    assert found
    return client.post(
        path,
        headers={
            "origin": f"http://127.0.0.1:{PORT}",
            "content-type": "application/x-www-form-urlencoded",
        },
        content=urlencode({"csrf": found[1], **fields}),
    )


@contextmanager
def at_most(seconds: int) -> Iterator[None]:
    """Fail instead of hanging."""

    def stop(*_: object) -> None:
        pytest.fail(f"still working after {seconds} seconds")

    before = signal.signal(signal.SIGALRM, stop)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, before)


# 1. A suggestion that has just changed is applied by the second press of a double click.


def test_a_press_meant_for_the_old_before_and_after_does_not_apply_the_new_one(
    session: Session,
) -> None:
    preferences_path().write_text("hard_constraints:\n  locations: ['Boston, MA']\n")
    change = PreferenceChange(key="locations", action="remove", value="Boston, MA")
    wanted = propose(session, change, NOW)
    client = browser(session)
    page = client.get("/conversation").text  # the one page the user has seen
    assert "Jobs anywhere are shown" in page
    form = {
        name: value
        for name, value in re.findall(
            r'name="([^"]+)" value="([^"]*)"',
            page.split(f"/proposals/{wanted.id}/accept")[1].split("</form>")[0],
        )
        if name != "csrf"
    }
    preferences_path().write_text("hard_constraints:\n  locations: ['Boston, MA', 'Reno, NV']\n")
    press(client, f"/proposals/{wanted.id}/accept", **form)  # refused: "check it and press again"
    press(client, f"/proposals/{wanted.id}/accept", **form)  # the same old page, a double click
    saved = load_preferences()
    assert saved is not None
    assert saved.hard_constraints.locations == ["Boston, MA", "Reno, NV"]


# 2. A reply nested too deeply is not "an unexpected shape" but an unhandled RecursionError.


def test_add_a_job_survives_a_deeply_nested_reply(session: Session) -> None:
    client = browser(session, lambda: answers(DEEP))
    shown = press(client, "/add-job", url="https://boards.greenhouse.io/acme/jobs/1")
    assert shown.status_code == 200
    assert "unexpected shape" in shown.text


def test_follow_a_company_survives_a_deeply_nested_reply(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("careerhub.modules.jobs.find_boards.time.sleep", lambda _: None)
    source = Source(kind="manual", name="Added by you", url="manual://added-by-you")
    company = Company(name="Acme", name_key="acme")
    session.add_all([source, company])
    session.flush()
    job = Job(
        source_id=source.id, company_id=company.id, external_id="1", title="Engineer",
        url="https://acme.example/1", dedupe_key="k", first_seen_at=NOW, last_seen_at=NOW,
    )  # fmt: skip
    session.add(job)
    session.commit()
    client = browser(session, lambda: answers(DEEP))
    assert press(client, f"/jobs/{job.id}/track").status_code == 200


def test_one_deeply_nested_board_does_not_end_the_search_for_the_others(session: Session) -> None:
    def board(request: httpx.Request) -> httpx.Response:
        if "acme" in str(request.url):
            return httpx.Response(200, text='{"jobs": ' + "[" * 3000 + "]" * 3000 + "}")
        return httpx.Response(200, json={"jobs": [{"company_name": "Zenith", "title": "x"}]})

    targets = [Target(name="Acme", enabled=True), Target(name="Zenith", enabled=True)]
    client = httpx.Client(transport=httpx.MockTransport(board))
    report = find_boards(session, targets, client, sleep=lambda _: None)
    assert [name for name, _ in report.found] == ["Zenith"]


def test_a_deeply_nested_feed_marks_its_source_as_failing(session: Session) -> None:
    source = Source(
        kind="greenhouse", name="Acme", url="https://boards.greenhouse.io/acme",
        status="approved", config={"board": "acme"}, health="ok",
    )  # fmt: skip
    session.add(source)
    session.commit()
    with pytest.raises(FetchError):
        ingest_greenhouse(session, source, answers(DEEP))
    assert source.health == "failing"


# 3. The careers page reader's limits: memory, and time in all.


def test_a_page_packed_twice_is_not_unpacked_past_the_limit() -> None:
    packed = gzip.compress(gzip.compress(bytes(100_000_000), 1))
    assert len(packed) < 5_000

    def site(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-encoding": "gzip, gzip"}, stream=httpx.ByteStream(packed)
        )

    client = httpx.Client(transport=httpx.MockTransport(site))
    tracemalloc.start()
    try:
        careers_page._read_capped(client, "https://acme.example/", careers_page.MAX_BYTES)
        most = tracemalloc.get_traced_memory()[1]
    except httpx.HTTPError:  # refusing such a page is fine too
        most = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert most < 10 * careers_page.MAX_BYTES


def test_a_page_that_trickles_in_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1000.0]
    for name in ("monotonic", "time", "perf_counter"):
        monkeypatch.setattr(time, name, lambda: clock[0])
    monkeypatch.setattr(careers_page, "resolve_host", lambda _: ["93.184.216.34"])
    monkeypatch.setattr(careers_page, "MAX_BYTES", 5_000)

    class Trickle(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            while True:
                clock[0] += careers_page.TIMEOUT_SECONDS - 1  # never long enough to time out
                yield b"x"

    def site(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, stream=Trickle())

    client = httpx.Client(transport=httpx.MockTransport(site))
    careers_page.read_careers_page("https://acme.example/careers", client)
    assert clock[0] - 1000.0 < 600, f"it waited {(clock[0] - 1000) / 3600:.0f} hours"


# 4. Small files that keep an import or a page busy.


def test_an_excel_row_numbered_ten_billion_does_not_hang_the_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("careerhub.modules.network.layouts.EXCEL_ROWS", 10_000)  # a million is slow
    book = openpyxl.Workbook()
    assert book.active is not None
    book.active.append(["Name", "Company"])
    book.active.append(["Ada Invented", "Acme"])
    plain = io.BytesIO()
    book.save(plain)
    path = tmp_path / "alumni.xlsx"
    with zipfile.ZipFile(plain) as old, zipfile.ZipFile(path, "w") as new:
        for name in old.namelist():
            data = old.read(name)
            if name.endswith("sheet1.xml"):
                assert b'<row r="2"' in data
                data = data.replace(b'<row r="2"', b'<row r="10000000000"')
            new.writestr(name, data)
    with at_most(5):
        try:
            read_table(path)
        except Exception as error:  # refusing it is fine
            assert type(error).__name__ == "ProfileFileError"


def test_empty_lines_in_a_calendar_file_do_not_hang_the_plan() -> None:
    event = "BEGIN:VEVENT\r\nUID:1\r\nDTSTART:20270104T100000Z\r\nDURATION:PT1H\r\nEND:VEVENT\r\n"
    blank = "\r\n" * 20_000  # 40 KB
    calendar = f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\n{blank}{event}END:VCALENDAR\r\n"
    with at_most(5):
        assert len(IcsCalendar(calendar, UTC).busy(NOW, NOW + timedelta(days=1))) == 1


# 5. A number in the address too long for Python to read.


@pytest.mark.parametrize(
    "address", ["/browse?page=", "/browse?source=", "/browse?as_of=", "/browse?min_score="]
    + ["/browse/label?skip="]
)  # fmt: skip
def test_a_very_long_number_in_the_address_is_ignored(session: Session, address: str) -> None:
    assert browser(session).get(address + "9" * 5_000).status_code == 200


# 6. What `hub web` prints in the terminal (uvicorn prints the traceback of a 500).


def test_an_error_while_saving_does_not_print_what_was_typed(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("careerhub.core.storage.BUSY_TIMEOUT_MS", 50)
    session.add(Person(full_name="Ada Invented", origin="linkedin"))
    session.commit()
    client = browser(session)
    client.get("/contacts")
    session.execute(text("BEGIN IMMEDIATE"))  # as while a nightly run is writing
    printed = ""
    client._transport.raise_server_exceptions = True  # type: ignore[attr-defined]
    try:
        press(client, "/people/1", email="ada@invented.example", was_email="")
    except Exception as error:
        printed = "".join(traceback.format_exception_only(error))  # the lines that name the error
    session.rollback()
    assert "database is locked" in printed
    assert "ada@invented.example" not in printed


@pytest.mark.parametrize("word", ["utf-8", "none", "aws-chunked"])
def test_a_page_with_a_wrong_packing_name(word: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "careerhub.modules.jobs.careers_page.resolve_host", lambda host: ["93.184.216.34"]
    )

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        page = b'<a href="https://jobs.lever.co/acme">Jobs</a>'
        return httpx.Response(200, headers={"content-encoding": word}, content=page)

    client = httpx.Client(transport=httpx.MockTransport(answer))
    assert careers_page.read_careers_page("https://acme.example/careers", client).board is not None
