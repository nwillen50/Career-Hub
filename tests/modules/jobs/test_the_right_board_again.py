"""What the second review found in the first version of CH-357. Made-up data."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.cli import _find_boards, _sources_add
from careerhub.core.migrate import migrate
from careerhub.core.models import Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.find_boards import find_boards
from careerhub.modules.jobs.manual import add_job
from careerhub.modules.jobs.robots import parse_robots
from careerhub.modules.jobs.sources import approve_source, propose_source, reject_source
from careerhub.modules.jobs.targets import Target, save_targets


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def web(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


# --- boards ---


def lever_answer(token: str, text: str) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v0/postings/{token}":
            link = f"https://jobs.lever.co/{token}/1"
            posting = {"id": "1", "text": "Analyst", "hostedUrl": link, "descriptionPlain": text}
            return httpx.Response(200, json=[posting])
        return httpx.Response(404)

    return web(answer)


@pytest.mark.parametrize(
    "text",
    [
        "About us\nNorthwind builds small wind turbines.",
        "About us\n\n\u2022\u00a0Northwind builds small wind turbines.",
        "See https://northwind.example\nNorthwind builds small wind turbines.",
    ],
    ids=["line-start", "no-break-space", "after-an-address"],
)
def test_a_posting_that_names_the_company_at_a_line_start_names_it(
    session: Session, text: str
) -> None:
    targets = [Target(name="Northwind", enabled=True)]
    find_boards(session, targets, lever_answer("northwind", text), sleep=lambda _: None)
    assert targets[0].board == "northwind"


def test_rejecting_a_double_keeps_the_board_of_an_approved_source(session: Session) -> None:
    """The same board under Greenhouse's other address: rejecting the second copy is right."""
    mine = propose_source(
        session, "greenhouse", "Acme", "https://job-boards.greenhouse.io/acme", {"board": "acme"}
    )
    approve_source(session, mine.id)
    double = propose_source(
        session, "greenhouse", "Acme", "https://boards.greenhouse.io/acme", {"board": "acme"}
    )
    reject_source(session, double.id)
    targets = [Target(name="Acme", enabled=True, board_kind="greenhouse", board="acme")]
    find_boards(session, targets, web(lambda r: httpx.Response(404)), sleep=lambda _: None)
    assert targets[0].board == "acme"


def test_a_board_rejected_for_one_company_is_still_found_for_its_owner(session: Session) -> None:
    wrong = propose_source(
        session, "lever", "Apex Robotics", "https://jobs.lever.co/apex", {"board": "apex"}
    )
    reject_source(session, wrong.id)
    targets = [Target(name="Apex", enabled=True)]
    http = lever_answer("apex", "At Apex we climb.")
    report = find_boards(session, targets, http, sleep=lambda _: None)
    assert not report.missed, "told 'No board found' although its board answers and names it"


@pytest.mark.parametrize(
    ("kind", "address", "board"),
    [
        ("lever", "https://Jobs.Lever.co/acme", "acme"),
        ("greenhouse", "https://Boards.Greenhouse.io/acme/", "acme"),
        ("ashby", "https://jobs.ashbyhq.com/Acme/", "Acme"),
        ("lever", "https://jobs.eu.lever.co/acme/", "acme"),
        ("greenhouse", "https://boards.greenhouse.io/acme?gh_src=1#jobs", "acme"),
        ("greenhouse", "https://boards-api.greenhouse.io/v1/boards/acme", "acme"),
        ("lever", "jobs.lever.co/acme", "acme"),
        ("lever", "https://jobs.lever.co//acme", "acme"),
        ("greenhouse", "https://boards.greenhouse.io/x", "x"),
    ],
)
def test_normal_board_addresses_are_accepted(
    session: Session, kind: str, address: str, board: str
) -> None:
    assert _sources_add(session, kind, "Acme", address) == 0
    assert session.scalars(select(Source)).one().config["board"] == board


# --- robots.txt ---


def allows(robots: str, path: str) -> bool:
    return parse_robots(robots, "CareerHub").allows(f"https://acme.example{path}")


@pytest.mark.parametrize(
    ("robots", "path", "allowed"),
    [
        ("User-agent: *\nDisallow: /\nAllow: /%2A\n", "/careers", False),
        ("User-agent: *\nDisallow: /%2A\n", "/careers", True),
        ("User-agent: *\nDisallow: /careers%24\n", "/careers$/x", False),
        ("User-agent: *\nDisallow: /a%2Fb\n", "/a/b", True),
        ("User-agent: *\nCrawl-delay: 5\nDisallow: /careers\n", "/careers", False),
        ("User-agent: CareerHub\nDisallow:\n\nUser-agent: *\nDisallow: /\n", "/careers", True),
        ("User-agent: *\nDisallow: /*?\n", "/careers", True),
        ("User-agent: *\nDisallow: /caf%C3%A9\n", "/caf\u00e9", False),
        ("<html><p>Disallow: /</p></html>", "/careers", True),
    ],
)
def test_robots_rules(robots: str, path: str, allowed: bool) -> None:
    assert allows(robots, path) is allowed


def test_a_robots_file_with_many_names_is_read_quickly() -> None:
    """60 KB; the limit is 500 KB, which takes about 70 times longer and gigabytes of memory."""
    robots = "User-agent:*\n" * 3000 + "Allow:/\n" * 3000
    started = time.process_time()
    allows(robots, "/careers")
    assert time.process_time() - started < 3


# --- links ---


def test_a_place_on_a_jobs_own_page_is_still_that_job(session: Session) -> None:
    http = web(lambda r: httpx.Response(404))
    page = "https://acme.example/careers/data-analyst"
    add_job(session, page, "Acme", "Data Analyst", "Analyze data.", http)
    again = add_job(session, f"{page}#section-2", None, None, None, http)
    assert again.listed


def test_an_unsure_board_says_how_to_use_it(
    session: Session, capsys: pytest.CaptureFixture[str]
) -> None:
    save_targets([Target(name="Northwind", enabled=True)])
    text = "We build small wind turbines."
    _find_boards(session, lever_answer("northwind", text))
    out = capsys.readouterr().out
    assert "Found Northwind" in out or "sources add" in out or "jobs.lever.co" in out
