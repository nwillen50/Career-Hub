"""Fetching pages, closing jobs, and undoing merges (mutation review). All made up, no network."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.companies import (
    find_companies,
    get_or_create_company,
    merge_companies,
    split_company,
    suggest_merges,
)
from careerhub.core.migrate import migrate
from careerhub.core.models import Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import (
    FetchError,
    NormalizedJob,
    approve_source,
    careers_page,
    ingest_greenhouse,
    ingest_lever,
    propose_source,
    store_jobs,
)
from careerhub.modules.jobs.careers_page import allowed_address, read_careers_page
from careerhub.modules.jobs.ingest import STREAK_KEY
from careerhub.web.app import MAX_FORM_BYTES, create_app

BOARD = '<a href="https://jobs.lever.co/fjordlabs">Jobs</a>'
PUBLIC = "93.184.216.34"


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


@pytest.fixture
def addresses(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """What each host name points to; a public address unless a test says otherwise."""
    known: dict[str, list[str]] = {}
    monkeypatch.setattr(careers_page, "resolve_host", lambda host: known.get(host, [PUBLIC]))
    return known


def site(routes: dict[str, httpx.Response], seen: list[str]) -> httpx.Client:
    """Answer from `routes`, with 404 for the rest, and record each request."""

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return routes.get(str(request.url), httpx.Response(404))

    return httpx.Client(transport=httpx.MockTransport(handle))


def moved(to: str) -> httpx.Response:
    """Return a redirect."""
    return httpx.Response(302, headers={"location": to})


def test_every_address_of_a_name_must_be_public(addresses: dict[str, list[str]]) -> None:
    """The connection may use any of them, so one private address is enough to refuse."""
    addresses["acme.example"] = [PUBLIC, "192.168.1.1"]
    assert allowed_address("https://acme.example/jobs") is not None


def test_a_redirect_of_robots_txt_to_a_private_address_is_not_followed(
    addresses: dict[str, list[str]],
) -> None:
    addresses["www.acme.example"] = ["192.168.1.1"]
    seen: list[str] = []
    there = moved("https://www.acme.example/robots.txt")
    web = site({"https://acme.example/robots.txt": there}, seen)
    assert "robots.txt" in (read_careers_page("https://acme.example/jobs", web).problem or "")
    assert seen == ["https://acme.example/robots.txt"]


def test_after_a_redirect_the_new_names_own_robots_txt_counts(
    addresses: dict[str, list[str]],
) -> None:
    seen: list[str] = []
    web = site(
        {
            "https://acme.example/jobs": moved("https://www.acme.example/jobs"),
            "https://www.acme.example/robots.txt": httpx.Response(
                200, text="User-agent: *\nDisallow: /jobs\n"
            ),
            "https://www.acme.example/jobs": httpx.Response(200, text=BOARD),
        },
        seen,
    )
    result = read_careers_page("https://acme.example/jobs", web)
    assert result.board is None and "https://www.acme.example/jobs" not in seen


def source(session: Session, kind: str, name: str = "Acme") -> Source:
    """Add an approved source."""
    row = propose_source(session, kind, name, f"https://x/{kind}/{name}", {"board": "acme"})
    return approve_source(session, row.id)


def board(listing: Any, per_job: int) -> httpx.Client:
    """A job board: its listing, and one status for every single posting."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.rstrip("/").endswith(("/jobs", "/acme")):
            return httpx.Response(200, content=json.dumps(listing))
        return httpx.Response(per_job, content="{}")

    return httpx.Client(transport=httpx.MockTransport(handle))


def statuses(session: Session) -> set[str]:
    """Return the different statuses of all jobs."""
    return {job.status for job in session.scalars(select(Job))}


@pytest.mark.parametrize("status", [500, 403, 429, 302])
def test_a_lever_check_that_fails_closes_nothing(session: Session, status: int) -> None:
    postings = [
        {"id": f"p{i}", "text": f"Role {i}", "hostedUrl": f"https://l/{i}", "categories": {}}
        for i in range(3)
    ]
    lever = source(session, "lever")
    ingest_lever(session, lever, board(postings, 200))
    with pytest.raises(FetchError, match="kept them"):
        ingest_lever(session, lever, board([], status))
    assert statuses(session) == {"new"}


def test_jobs_the_board_still_answers_for_are_not_closed_after_many_empty_nights(
    session: Session,
) -> None:
    """Earlier nights nobody could tell; now the board says that the jobs are there."""
    jobs = [{"id": i, "title": f"Role {i}", "absolute_url": f"https://g/{i}"} for i in range(1, 4)]
    greenhouse = source(session, "greenhouse")
    ingest_greenhouse(session, greenhouse, board({"jobs": jobs}, 200))
    greenhouse.config = {**greenhouse.config, STREAK_KEY: "9"}
    session.commit()
    with pytest.raises(FetchError, match="kept them"):
        ingest_greenhouse(session, greenhouse, board({"jobs": []}, 200))
    assert statuses(session) == {"new"}


def test_splitting_restores_the_notes_and_links(session: Session) -> None:
    """A merge is undone in full: your notes, and which postings were shown as one."""
    for kind, company, number in (
        ("greenhouse", "Acme", "1"),
        ("lever", "Acme Robotics", "2"),
        ("ashby", "Acme Robotics", "3"),
    ):
        item = NormalizedJob(company, number, "Engineer", f"https://x/{number}", "Boston", "t")
        store_jobs(session, source(session, kind, company), [item])
    acme = find_companies(session, "Acme")[0]
    robotics = find_companies(session, "Acme Robotics")[0]
    robotics.notes = "Met them at the fair."
    session.commit()
    before = {job.external_id: job.duplicate_of_id for job in session.scalars(select(Job))}
    assert before["3"] is not None
    merge_companies(session, acme, robotics)
    session.commit()
    split_company(session, acme, "Acme Robotics")
    restored = find_companies(session, "Acme Robotics")[0]
    assert restored.notes == "Met them at the fair."
    after = {job.external_id: job.duplicate_of_id for job in session.scalars(select(Job))}
    assert after == before
    assert suggest_merges(session) == 0


def test_a_merge_made_by_hand_is_not_suggested_after_the_split(session: Session) -> None:
    """No suggestion was made before the merge, so only the split can record the "no"."""
    acme = get_or_create_company(session, "Acme")
    robotics = get_or_create_company(session, "Acme Robotics")
    assert acme is not None and robotics is not None
    merge_companies(session, acme, robotics)
    session.commit()
    split_company(session, acme, "Acme Robotics")
    assert suggest_merges(session) == 0


def test_a_form_over_the_size_limit_is_refused() -> None:
    """Also with the right token: nothing in the app needs a form this large."""
    app = create_app("t", 8765, lambda: True)
    browser = TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)
    browser.get("/?t=t")
    found = re.search(r'name="csrf" value="([^"]+)"', browser.get("/today").text)
    assert found
    form = {"content-type": "application/x-www-form-urlencoded"}
    body = f"csrf={found[1]}&note=" + "x" * MAX_FORM_BYTES
    assert browser.post("/session/end", headers=form, content=body).status_code == 403
    assert browser.post("/session/end", headers=form, content=f"csrf={found[1]}").status_code == 200
