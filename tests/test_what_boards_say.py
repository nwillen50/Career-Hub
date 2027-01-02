"""What a job board's answer does to the list (the gaps of a mutation pass). Made-up data."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import ashby, careers_page, ingest_greenhouse, lever
from careerhub.modules.jobs.find_boards import find_boards
from careerhub.modules.jobs.manual import add_job, set_manual_job_closed
from careerhub.modules.jobs.targets import Target


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(careers_page, "resolve_host", lambda host: ["93.184.216.34"])
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def answering(pages: dict[str, Any], asked: list[str] | None = None) -> httpx.Client:
    """A client that answers the addresses in `pages` (JSON, or a page's text); others are 404."""

    def reply(request: httpx.Request) -> httpx.Response:
        address = f"{request.url.host}{request.url.path}"
        if asked is not None:
            asked.append(address)
        body = pages.get(address)
        if isinstance(body, str):
            return httpx.Response(200, text=body)
        return httpx.Response(404) if body is None else httpx.Response(200, json=body)

    return httpx.Client(transport=httpx.MockTransport(reply))


def test_a_bonus_named_before_the_salary_is_not_the_salary() -> None:
    bonus = {"compensationType": "Bonus", "minValue": 5000, "maxValue": 9000}
    salary = {"compensationType": "Salary", "minValue": 90000, "maxValue": 110000}
    posting = {"compensation": {"summaryComponents": [bonus, salary]}}
    assert ashby.compensation_line(posting) == "Compensation: USD 90000 to 110000"


def test_a_european_job_is_looked_up_in_europe() -> None:
    """The American site knows none of them, so every one would look closed."""
    source = Source(kind="lever", name="Acme", url="x", config={"board": "acme", "region": "eu"})
    asked: list[str] = []
    client = answering({"api.eu.lever.co/v0/postings/acme/p1": {}}, asked)
    assert lever.job_is_gone(source, Job(external_id="p1"), client) is False
    assert asked == ["api.eu.lever.co/v0/postings/acme/p1"]


@pytest.mark.parametrize(("left", "still_open"), [(2, 2), (1, 4)])
def test_a_small_board_may_lose_half_its_jobs_but_not_more(
    session: Session, left: int, still_open: int
) -> None:
    jobs = [
        {"id": i, "title": f"Role {i}", "absolute_url": f"https://g.example/{i}"} for i in range(4)
    ]
    source = Source(
        kind="greenhouse", name="Acme", url="x", status="approved", config={"board": "acme"}
    )
    session.add(source)
    board = "boards-api.greenhouse.io/v1/boards/acme/jobs"
    there = {f"{board}/{i}": {} for i in range(4)}  # asked one by one, each is still there
    ingest_greenhouse(session, source, answering({board: {"jobs": jobs}}))
    report = ingest_greenhouse(session, source, answering({**there, board: {"jobs": jobs[:left]}}))
    assert sum(job.status != "closed" for job in session.scalars(select(Job))) == still_open
    assert bool(report.note) == (left == 1)


def test_a_job_you_closed_can_be_added_again(session: Session) -> None:
    """It was "already in your list", where it is not shown any more."""
    given = ("https://acme.example/jobs/engineer", "Acme", "Engineer", "Build things.")
    first = add_job(session, *given, client=answering({}))
    set_manual_job_closed(session, first.job.id, True)
    again = add_job(session, *given, client=answering({}))
    assert not again.listed
    assert again.job.status != "closed"


def test_a_board_without_jobs_is_no_find(session: Session) -> None:
    empty = {"boards-api.greenhouse.io/v1/boards/acme/jobs": {"jobs": []}}
    lines: list[str] = []
    target = Target(name="Acme", enabled=True)
    report = find_boards(session, [target], answering(empty), lambda _: None, lines.append)
    assert (report.found, report.uncertain, report.missed) == ([], [], ["Acme"])
    assert "up to about 1 minute " in lines[0]  # not "0 minutes"


CAREERS = "https://acme.example/careers"
LINK = '<a href="https://jobs.lever.co/acme">Jobs</a>'


def test_the_board_a_page_names_again_is_not_called_the_old_one(session: Session) -> None:
    target = Target(name="Acme", enabled=True, board_kind="lever", board="acme")
    lines = careers_page.track_company(
        session, [target], "Acme", CAREERS, answering({"acme.example/careers": LINK})
    )
    assert lines[-1] == "Its board is already known (lever:acme)."
    assert session.scalars(select(Source)).all() == []


def test_a_company_that_moved_to_a_readable_board_is_supported(session: Session) -> None:
    target = Target(name="Acme", enabled=True, unsupported_ats="Workday")
    client = answering({"acme.example/careers": LINK})
    careers_page.track_company(session, [target], "Acme", CAREERS, client)
    assert (target.board, target.unsupported_ats) == ("acme", None)


def test_the_page_of_an_error_says_nothing_about_the_board() -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text=LINK if request.url.path == "/careers" else "")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(careers_page, "resolve_host", lambda host: ["93.184.216.34"])
        client = httpx.Client(transport=httpx.MockTransport(reply))
        found = careers_page.read_careers_page(CAREERS, client)
    assert found.board is None and found.problem == "The careers page answered with 404."
