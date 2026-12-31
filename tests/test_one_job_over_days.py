"""One job stays one job, and keeps what you wrote on it, over days (CH-350). Made-up data."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.companies import merge_companies, split_company
from careerhub.core.migrate import migrate
from careerhub.core.models import Application, Company, Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import NormalizedJob, store_jobs
from careerhub.modules.jobs.adapters import ADAPTERS
from careerhub.modules.jobs.applications import track, tracker_rows
from careerhub.modules.jobs.manual import add_job, manual_source
from careerhub.modules.jobs.reactions import handled_job_ids, react
from careerhub.modules.jobs.store import only_visible_copies
from careerhub.web.app import create_app

LEVER = {
    "id": "aaaa-1",
    "text": "Engineer",
    "hostedUrl": "https://jobs.lever.co/acmerobotics/aaaa-1",
    "categories": {"location": "Boston, MA"},
}


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail instead of connecting, should a test forget its fake client."""

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a test tried to use the network")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def lever(listing: list[dict[str, Any]]) -> httpx.Client:
    """Answer for one company's Lever board: the list, and one posting by itself."""
    routes: dict[str, Any] = {
        "/v0/postings/acmerobotics": listing,
        "/v0/postings/acmerobotics/aaaa-1": LEVER,
    }

    def reply(request: httpx.Request) -> httpx.Response:
        found = routes.get(request.url.path)
        return httpx.Response(404) if found is None else httpx.Response(200, json=found)

    return httpx.Client(transport=httpx.MockTransport(reply))


def board(session: Session) -> Source:
    row = Source(
        kind="lever", name="Acme Robotics", url="https://jobs.lever.co/acmerobotics",
        status="approved", config={"board": "acmerobotics"},
    )  # fmt: skip
    session.add(row)
    session.commit()
    return row


def cards(session: Session) -> list[Job]:
    return list(session.scalars(only_visible_copies(select(Job).where(Job.status != "closed"))))


@pytest.mark.parametrize("bad", [[], [{"text": "No id"}]], ids=["clean", "one-unreadable"])
def test_a_job_you_applied_to_by_link_stays_one_job_when_its_board_has_a_bad_record(
    session: Session, bad: list[dict[str, Any]]
) -> None:
    added = add_job(session, str(LEVER["hostedUrl"]), client=lever([LEVER])).job
    react(session, added.id, "applied")
    source = board(session)  # approved later
    ADAPTERS["lever"](session, source, lever([LEVER, *bad]))
    ADAPTERS["lever"](session, source, lever([LEVER]))  # the next night all is well again
    assert len(cards(session)) == 1
    assert {job.id for job in cards(session)} <= handled_job_ids(session)


def test_the_tracker_does_not_call_a_job_closed_that_its_board_lists_again(
    session: Session,
) -> None:
    source = board(session)
    other = NormalizedJob("Acme Robotics", "o1", "Analyst", "https://e.x/o1", "Boston, MA", "t")
    job = NormalizedJob("Acme Robotics", "p1", "Engineer", "https://e.x/p1", "Boston, MA", "t")
    added = add_job(
        session, "https://jobs.example/1", "Acme Robotics", "Engineer", "Pasted", client=lever([])
    ).job
    track(session, added.id, "interested")
    store_jobs(session, source, [other, job])
    store_jobs(session, source, [other])  # one night without it
    assert [row.posting_closed for row in tracker_rows(session)] == [True]
    store_jobs(session, source, [other, job])  # and it is back
    assert "Engineer" in [card.title for card in cards(session)]
    assert [row.posting_closed for row in tracker_rows(session)] == [False]


def test_a_tracker_page_left_open_does_not_write_on_another_job(session: Session) -> None:
    source = board(session)
    store_jobs(
        session, source,
        [NormalizedJob("Acme", n, f"Role {n}", f"https://e.x/{n}", "Boston, MA") for n in "12"],
    )  # fmt: skip
    first, second = session.scalars(select(Job).order_by(Job.id)).all()
    react(session, first.id, "interested")
    app = create_app("t", 8765, lambda: True, session_factory(session.get_bind()))
    web = TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)
    web.get("/?t=t")
    page = web.get("/tracker").text  # tab one stays open
    action = re.search(r'action="(/applications/[^"]+)"', page)
    hidden = dict(re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', page))
    assert action
    react(session, first.id, "not_interested")  # in tab two
    react(session, second.id, "interested")
    typed = {**hidden, "status": "interested", "follow_up": "", "next_step": "Ask Dana (Role 1)"}
    web.post(action[1], data=typed, headers={"origin": "http://127.0.0.1:8765"})
    session.expire_all()
    saved = session.scalars(select(Application).where(Application.job_id == second.id)).one()
    assert saved.next_step is None


START = datetime(2026, 12, 28, 6, tzinfo=UTC)


class Nights:
    """Boards of two companies and a search site, listed on chosen days."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.sources = {
            name: Source(kind=kind, name=name, url=name, status="approved")
            for name, kind in (
                ("Acme", "greenhouse"), ("Acme Robotics", "greenhouse"), ("Muse", "themuse"),
            )
        }  # fmt: skip
        session.add_all(self.sources.values())
        session.commit()

    def lists(self, day: int, where: str, *ids: str, company: str = "Acme") -> None:
        """Store what `where` lists on `day`: one "Engineer" posting per id."""
        source = self.sources[where]
        now = START + timedelta(days=day)
        name = company if where == "Muse" else where
        jobs = [
            NormalizedJob(
                name, i, "Engineer", f"https://e.x/{i}", "Boston, MA", "t", {"company_name": name}
            )
            for i in ids
        ]  # fmt: skip
        store_jobs(self.session, source, jobs, now=now, partial=where == "Muse")
        source.last_fetched_at = now
        self.session.commit()

    def shown(self) -> list[str]:
        return sorted(job.external_id for job in cards(self.session))


def test_a_stale_search_copy_gives_no_second_card_beside_a_stand_in(session: Session) -> None:
    """Two openings; one ends. The other's first copy, at the search site, is gone already."""
    nights = Nights(session)
    nights.lists(0, "Muse", "m1")
    nights.lists(1, "Acme", "a1")  # a copy of m1
    for day in range(2, 20):  # the search site drops m1, which closes after 14 days
        nights.lists(day, "Muse")
        nights.lists(day, "Acme", "a1")
    nights.lists(20, "Acme", "a1", "a2")
    nights.lists(20, "Muse", "m2")  # a copy of a2
    assert nights.shown() == ["a1", "a2"]
    nights.lists(21, "Acme", "a1")  # a2 ends; the search site is slow to notice
    nights.lists(21, "Muse", "m2")
    assert nights.shown() == ["a1"]


def test_a_split_does_not_make_two_cards_of_one_opening(session: Session) -> None:
    nights = Nights(session)
    nights.lists(0, "Acme", "a1")
    nights.lists(0, "Muse", "m1", company="Acme Robotics")
    nights.lists(1, "Acme Robotics", "r1")
    acme, robotics = (
        session.scalars(select(Company).where(Company.name == name)).one()
        for name in ("Acme", "Acme Robotics")
    )
    merge_companies(session, acme, robotics)
    nights.lists(2, "Acme")  # every opening ends
    nights.lists(2, "Acme Robotics")
    nights.lists(2, "Muse")
    nights.lists(5, "Muse", "m2", company="Acme Robotics")  # and one is posted again
    nights.lists(5, "Acme Robotics", "r2")
    assert len(nights.shown()) == 1
    split_company(session, acme, "Acme Robotics")
    assert len(nights.shown()) == 1


# --- What the second review found in the first version ---
def a_source(session: Session, kind: str) -> Source:
    row = Source(kind=kind, name=kind, url=kind, status="approved")
    session.add(row)
    session.commit()
    return row


def an_engineer(number: str, place: str | None = "Boston, MA") -> NormalizedJob:
    return NormalizedJob("Acme", number, "Engineer", f"https://e.x/{number}", place, "t")


def posting(session: Session, number: str) -> Job:
    return session.scalars(select(Job).where(Job.external_id == number)).one()


def shown(session: Session) -> set[str]:
    query = only_visible_copies(select(Job).where(Job.status != "closed"))
    return {found.external_id for found in session.scalars(query)}


def test_the_tracker_says_closed_when_only_a_hidden_stale_search_copy_is_open(
    session: Session,
) -> None:
    """The board has two openings; the tracked one ends, and the search site hasn't noticed."""
    board, muse = a_source(session, "greenhouse"), a_source(session, "themuse")
    store_jobs(session, board, [an_engineer("a1"), an_engineer("a2")])
    store_jobs(session, muse, [an_engineer("m1")], partial=True)  # a copy of a1
    track(session, posting(session, "a1").id, "interested")
    store_jobs(session, board, [an_engineer("a2")])
    store_jobs(session, muse, [an_engineer("m1")], partial=True)  # still listed there
    assert shown(session) == {"a2"}  # Today knows that m1 is stale
    assert [row.posting_closed for row in tracker_rows(session)] == [True]


def test_a_pasted_job_is_not_tied_to_one_of_two_openings_on_a_bad_night(
    session: Session,
) -> None:
    """One of the board's two "Engineer" records can't be read; which one was pasted is unknown."""
    store_jobs(session, manual_source(session), [an_engineer("pasted", None)], close_missing=False)
    board = a_source(session, "greenhouse")
    store_jobs(
        session, board, [an_engineer("p1")], partial=True, close_missing=False
    )  # one skipped
    store_jobs(session, board, [an_engineer("p1"), an_engineer("p2")])  # both are read
    store_jobs(session, board, [an_engineer("p2")])  # p1 ends
    assert posting(session, "pasted").status != "closed"
