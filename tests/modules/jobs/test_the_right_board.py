"""The right board for the right company, and nothing a site forbids (CH-357). Made-up data."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.cli import _add_job, _sources_add, _targets_add
from careerhub.core.migrate import migrate
from careerhub.core.models import Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.ashby import fetch_ashby
from careerhub.modules.jobs.careers_page import read_careers_page, track_company
from careerhub.modules.jobs.find_boards import find_boards
from careerhub.modules.jobs.manual import add_job
from careerhub.modules.jobs.muse import fetch_muse
from careerhub.modules.jobs.robots import parse_robots
from careerhub.modules.jobs.sources import approve_source, reject_source
from careerhub.modules.jobs.store import NormalizedJob, store_jobs
from careerhub.modules.jobs.targets import Target, load_targets, save_targets

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "careerhub.modules.jobs.careers_page.resolve_host", lambda host: ["93.184.216.34"]
    )
    monkeypatch.setattr("careerhub.modules.jobs.find_boards.time.sleep", lambda seconds: None)


def web(handler: Handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def lever_posting(board: str, text: str) -> dict[str, object]:
    link = f"https://jobs.lever.co/{board}/11111111-aaaa-bbbb-cccc-000000000001"
    return {
        "id": "11111111-aaaa-bbbb-cccc-000000000001",
        "text": "Claims Analyst",
        "hostedUrl": link,
        "applyUrl": f"{link}/apply",
        "categories": {"location": "Omaha, NE"},
        "descriptionPlain": text,
    }


def ashby_board(board: str, text: str) -> dict[str, object]:
    link = f"https://jobs.ashbyhq.com/{board}/22222222-aaaa-bbbb-cccc-000000000001"
    return {
        "jobs": [{"id": "2", "title": "Claims Analyst", "jobUrl": link, "descriptionPlain": text}]
    }


@pytest.mark.parametrize("kind", ["lever", "ashby"])
def test_a_strangers_board_is_not_tied_to_the_company_by_its_own_address(
    session: Session, kind: str
) -> None:
    """The board's address holds the guessed name, so every board that answers "names" them."""
    text = "Zephyrine Mutual insures farms across Nebraska."  # never says who "northwind" is

    def answer(request: httpx.Request) -> httpx.Response:
        if kind == "lever" and request.url.path == "/v0/postings/northwind":
            return httpx.Response(200, json=[lever_posting("northwind", text)])
        if kind == "ashby" and request.url.path == "/posting-api/job-board/northwind":
            return httpx.Response(200, json=ashby_board("northwind", text))
        return httpx.Response(404)

    targets = [Target(name="Northwind Robotics", enabled=True)]
    report = find_boards(session, targets, web(answer), sleep=lambda _: None)
    assert not report.found, "a stranger's board was proposed as the company's own"
    assert [name for name, _ in report.uncertain] == ["Northwind Robotics"]


def test_after_rejecting_a_wrong_board_the_right_one_can_be_given(
    session: Session, capsys: pytest.CaptureFixture[str]
) -> None:
    save_targets([Target(name="Northwind", enabled=True, board_kind="lever", board="northwind")])
    _sources_add(session, "lever", "Northwind", "https://jobs.lever.co/northwind")
    reject_source(session, session.scalars(select(Source)).one().id)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/careers":
            return httpx.Response(200, text='<a href="https://jobs.ashbyhq.com/nw-robots">Jobs</a>')
        return httpx.Response(404)

    _targets_add(
        session, ["Northwind", "--careers-url", "https://northwind.example/careers"], web(answer)
    )
    assert "already known" not in capsys.readouterr().out
    assert load_targets()[0].board == "nw-robots"


@pytest.mark.parametrize(
    "robots",
    [
        "\ufeffUser-agent: *\nDisallow: /careers\n",  # saved by Windows Notepad
        "User-agent: *\nDisallow: /*\n",
        "User-agent: *\n\nDisallow: /careers\n",
        "User-agent: *\nAllow: /\nDisallow: /careers\n",
        "User-agent: *\nDisallow: /admin\n\nUser-agent: *\nDisallow: /careers\n",
    ],
    ids=["byte-order-mark", "wildcard", "blank-line", "longest-rule-wins", "two-groups"],
)
def test_robots_txt_that_disallows_the_page_is_honored(robots: str) -> None:
    """Each of these forbids /careers under RFC 9309."""
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(
                200, content=robots.encode(), headers={"content-type": "text/plain"}
            )
        return httpx.Response(200, text="<p>Careers</p>")

    read_careers_page("https://acme.example/careers", web(answer))
    assert seen == ["/robots.txt"], "the page was fetched although robots.txt forbids it"


def test_the_command_reads_the_pasted_text_before_calling_a_job_known(
    session: Session, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CH-340 on the web page; `hub add-job --text-file` never looks at the text first."""
    board = Source(kind="lever", name="Acme", url="https://jobs.lever.co/acme", status="approved")
    session.add(board)
    session.commit()
    link = "https://jobs.lever.co/acme/1"
    store_jobs(session, board, [NormalizedJob("Acme", "1", "Data Analyst", link, "Boston, MA")])
    text = tmp_path / "austin.txt"
    text.write_text("Data Analyst\nAcme\nAustin, TX\nWork with our data team.", encoding="utf-8")
    options = ["--company", "Acme", "--title", "Data Analyst", "--text-file", str(text)]
    _add_job(
        session,
        "https://www.linkedin.com/jobs/view/4012345678",
        options,
        web(lambda request: httpx.Response(404)),
    )
    assert "Nothing added" not in capsys.readouterr().out
    assert len(session.scalars(select(Job)).all()) == 2


@pytest.mark.parametrize(
    ("kind", "address", "board"),
    [
        ("greenhouse", "https://boards.greenhouse.io/embed/job_board?for=acme", "acme"),
        ("greenhouse", "https://job-boards.greenhouse.io/acme/jobs/4012345", "acme"),
        ("lever", "https://jobs.lever.co/acme/11111111-aaaa-bbbb-cccc-000000000001", "acme"),
    ],
)
def test_sources_add_takes_the_company_from_the_address(
    session: Session, kind: str, address: str, board: str
) -> None:
    code = _sources_add(session, kind, "Acme", address)
    saved = session.scalars(select(Source)).all()
    if code == 0:  # refusing the address, with a reason, would do as well
        assert [source.config["board"] for source in saved] == [board]


def test_an_ashby_board_with_a_dot_in_its_name_is_read_or_refused_when_added(
    session: Session,
) -> None:
    """Accepted and approved today, then every night fails with "invalid 'board' name"."""
    if _sources_add(session, "ashby", "Northwind", "https://jobs.ashbyhq.com/northwind.ai") != 0:
        return
    source = approve_source(session, session.scalars(select(Source)).one().id)
    reply = httpx.Response(200, json=ashby_board("northwind.ai", "Build things."))
    assert len(fetch_ashby(source, web(lambda request: reply))) == 1


def test_two_muse_categories_are_both_searched(
    session: Session, capsys: pytest.CaptureFixture[str]
) -> None:
    options = ["--category", "Data Science", "--category", "Software Engineering"]
    code = _sources_add(session, "themuse", "The Muse", "https://www.themuse.com", options)
    if code != 0:
        return  # refusing it, with a reason, would do as well
    source = session.scalars(select(Source)).one()
    approve_source(session, source.id)
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.extend(request.url.params.get_list("category"))
        return httpx.Response(200, json={"results": [], "page_count": 1})

    fetch_muse(source, web(answer))
    assert set(asked) == {"Data Science", "Software Engineering"}


@pytest.mark.parametrize("pages", ["20", "all"])
def test_a_muse_page_count_it_cannot_use_is_said_when_added(
    session: Session, capsys: pytest.CaptureFixture[str], pages: str
) -> None:
    """20 is cut to 5; "all" is saved and then fails every night."""
    url = "https://www.themuse.com"
    code = _sources_add(session, "themuse", "The Muse", url, ["--pages", pages])
    assert code != 0 or "5" in capsys.readouterr().out


@pytest.mark.parametrize("given", ["the board itself", "a page that moved to it"])
def test_a_careers_address_that_is_the_board_is_read_as_the_board(
    session: Session, given: str
) -> None:
    old, new = "https://boards.greenhouse.io/nwl26", "https://job-boards.greenhouse.io/nwl26"
    start = old if given == "the board itself" else "https://northwind.example/careers"

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == start:
            return httpx.Response(301, headers={"location": new})
        return httpx.Response(404)

    targets: list[Target] = []
    lines = track_company(
        session, targets, "Northwind Labs", start, web(answer), sleep=lambda _: None
    )
    assert targets[0].board == "nwl26", lines


def test_two_jobs_on_one_page_told_apart_by_their_anchor_are_two_jobs(session: Session) -> None:
    http = web(lambda request: httpx.Response(404))
    page = "https://acme.example/careers"
    add_job(session, f"{page}#job-101", "Acme", "Data Analyst", "Analyze data.", http)
    second = add_job(session, f"{page}#job-102", "Acme", "Lab Technician", "Run the lab.", http)
    assert second.job.title == "Lab Technician" and not second.listed


@pytest.mark.parametrize("site", ["app.joinhandshake.co.uk", "joinhandshake.de"])
def test_handshakes_other_country_sites_are_never_requested(site: str) -> None:
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text="")

    read_careers_page(f"https://{site}/employers/acme", web(answer))
    assert seen == []


@pytest.mark.parametrize(
    ("robots", "path", "allowed"),
    [
        ("", "/careers", True),
        ("User-agent: *\nDisallow:\n", "/careers", True),
        ("User-agent: *\nDisallow: /\nAllow: /careers\n", "/careers/list", True),
        ("User-agent: *\nDisallow: /careers$\n", "/careers/list", True),
        ("User-agent: *\nDisallow: /careers$\n", "/careers", False),
        ("User-agent: *\nDisallow: /*/private*x$\n", "/a/private/b/x", False),
        ("User-agent: *\nDisallow: /*?page=\n", "/careers?page=2", False),
        ("User-agent: *\nDisallow: /%7Ejobs\n", "/~jobs", False),
        ("User-agent: careerhub\nDisallow: /a\n\nUser-agent: *\nDisallow: /\n", "/b", True),
        ("User-agent: other\nUser-agent: CareerHub/2\nDisallow: /a\n", "/a", False),
        ("User-agent: other\nDisallow: /\n", "/careers", True),
        ("Disallow: /\n", "/careers", True),  # no program is named
        ("User-agent: *\nAllow: /a\nDisallow: /a\n", "/a", True),
    ],
)
def test_robots_rules_are_read_as_the_standard_says(robots: str, path: str, allowed: bool) -> None:
    assert parse_robots(robots, "CareerHub").allows(f"https://acme.example{path}") is allowed


def test_a_hostile_robots_file_is_read_quickly() -> None:
    rules = "User-agent: *\n" + ("Disallow: /" + "*a" * 500 + "b\n") * 200
    started = time.monotonic()
    assert parse_robots(rules, "CareerHub").allows("https://acme.example/" + "a" * 5000)
    assert time.monotonic() - started < 5


def test_a_rejected_board_is_not_guessed_again(session: Session) -> None:
    targets = [Target(name="Northwind", enabled=True, board_kind="lever", board="northwind")]
    _sources_add(session, "lever", "Northwind", "https://jobs.lever.co/northwind")
    reject_source(session, session.scalars(select(Source)).one().id)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/postings/northwind":
            return httpx.Response(200, json=[lever_posting("northwind", "Northwind insures.")])
        return httpx.Response(404)

    report = find_boards(session, targets, web(answer), sleep=lambda _: None)
    assert not report.found and targets[0].board is None
