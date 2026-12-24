"""One posting is one job, also when added by link or after a merge (CH-280). Made-up data."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.companies import decide_merge, pending_merges
from careerhub.core.migrate import migrate
from careerhub.core.models import Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import lever
from careerhub.modules.jobs.adapters import ADAPTERS
from careerhub.modules.jobs.filters import apply_filters
from careerhub.modules.jobs.manual import add_job
from careerhub.modules.jobs.store import (
    NormalizedJob,
    dedupe_key,
    only_visible_copies,
    store_jobs,
)
from careerhub.modules.jobs.targets import Target, save_targets
from careerhub.pipeline import extraction_order
from careerhub.profile.models import HardConstraints

LEVER = {
    "id": "aaaa-1",
    "text": "Engineer",
    "hostedUrl": "https://jobs.lever.co/acmerobotics/aaaa-1",
    "categories": {"location": "Boston, MA"},
}
ASHBY = {
    "id": "aaaa-1",
    "title": "Engineer",
    "jobUrl": "https://jobs.ashbyhq.com/acmerobotics/aaaa-1",
    "location": "Boston, MA",
}


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def source(session: Session, kind: str, name: str, board: str = "acmerobotics") -> Source:
    row = Source(
        kind=kind, name=name, url=f"{kind}/{name}", status="approved", config={"board": board}
    )
    session.add(row)
    session.commit()
    return row


def boards(kind: str) -> httpx.Client:
    """Answer for one company's board, as a list and one posting at a time."""
    routes: dict[str, Any] = {
        "/v0/postings/acmerobotics": [LEVER],
        "/v0/postings/acmerobotics/aaaa-1": LEVER,
        "/posting-api/job-board/acmerobotics": {"jobs": [ASHBY]},
    }

    def reply(request: httpx.Request) -> httpx.Response:
        found = routes.get(request.url.path)
        return httpx.Response(200, json=found) if found else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(reply))


def shown(session: Session) -> list[tuple[str, str]]:
    query = only_visible_copies(select(Job).where(Job.status != "closed")).order_by(Job.id)
    return [(job.title, job.company.name) for job in session.scalars(query)]


def link_for(kind: str) -> str:
    return str(LEVER["hostedUrl"] if kind == "lever" else ASHBY["jobUrl"])


@pytest.mark.parametrize("kind", ["lever", "ashby"])
def test_a_job_added_by_link_joins_the_boards_posting(session: Session, kind: str) -> None:
    http = boards(kind)
    assert add_job(session, link_for(kind), client=http).job.company.name == "Acmerobotics"
    board = source(session, kind, "Acme Robotics")  # approved later
    ADAPTERS[kind](session, board, http)
    assert shown(session) == [("Engineer", "Acme Robotics")]


@pytest.mark.parametrize("known_as", ["source", "target"])
def test_the_company_of_a_known_board_is_not_guessed(session: Session, known_as: str) -> None:
    if known_as == "source":
        source(session, "lever", "Acme Robotics")
    else:
        save_targets([Target(name="Acme Robotics", board_kind="lever", board="acmerobotics")])
    added = add_job(session, link_for("lever"), client=boards("lever")).job
    assert added.company.name == "Acme Robotics"


def item(company: str, number: int | str, title: str) -> NormalizedJob:
    url = f"https://e.x/{number}"
    return NormalizedJob(company, str(number), title, url, "Boston", "t", {"company_name": company})


def merged(session: Session) -> tuple[Source, Source]:
    """Merge "Acme Robotics" (its own board) into "Acme" (from a search site)."""
    board = source(session, "greenhouse", "Acme Robotics")
    search = source(session, "themuse", "The Muse")
    store_jobs(session, search, [item("Acme", "m1", "Analyst")], partial=True)
    store_jobs(session, board, [item("Acme Robotics", 1, "Engineer")])
    decide_merge(session, pending_merges(session)[0].id, True)
    return board, search


def test_after_a_merge_new_jobs_from_both_sources_are_still_one(session: Session) -> None:
    board, search = merged(session)
    store_jobs(session, search, [item("Acme", "m2", "Data Scientist")], partial=True)
    old_name = [item("Acme Robotics", 1, "Engineer"), item("Acme Robotics", 2, "Data Scientist")]
    store_jobs(session, board, old_name)
    assert shown(session).count(("Data Scientist", "Acme")) == 1


def test_after_a_merge_the_old_name_still_finds_the_job(session: Session) -> None:
    merged(session)
    link = "https://www.linkedin.com/jobs/view/99"
    assert add_job(session, link, "Acme Robotics", "Engineer", "Pasted").listed
    assert not add_job(session, link, "Nobody Inc", "Engineer", "Pasted").listed


def test_after_a_merge_the_old_name_still_excludes_and_still_ranks_first(session: Session) -> None:
    merged(session)
    job = session.scalars(select(Job).where(Job.external_id == "1")).one()
    result = apply_filters(job, None, HardConstraints(excluded_companies=["Acme Robotics"]))
    assert result.reasons == ["company Acme includes 'acme robotics', on your excluded list"]
    assert apply_filters(job, None, HardConstraints(excluded_companies=["Robotics"])).passed
    other = source(session, "lever", "Zed")
    store_jobs(session, other, [item("Zed", 9, "Newest")])
    everyone = list(session.scalars(select(Job).order_by(Job.id.desc())))
    assert everyone[0].title == "Newest"
    assert extraction_order(everyone, {"acme robotics"}, {})[-1].title == "Newest"


@pytest.mark.parametrize("kind", ["lever", "ashby"])
def test_a_job_a_search_site_had_first_is_one_job_and_closes(session: Session, kind: str) -> None:
    http = boards(kind)
    search = source(session, "themuse", "The Muse")
    found = NormalizedJob("Acme Robotics", "m1", "Engineer", "https://m.x/1", "Boston, MA", "t")
    store_jobs(session, search, [found], partial=True)
    mine = add_job(session, link_for(kind), client=http).job
    board = source(session, kind, "Acme Robotics")
    ADAPTERS[kind](session, board, http)
    assert len(shown(session)) == 1
    store_jobs(session, board, [item("Acme Robotics", "z", "Other")])  # it was taken down
    assert mine.status == "closed"


def test_the_upgrade_gives_old_rows_the_new_key(session: Session) -> None:
    """Rows saved between a merge and this change kept the old name's key."""
    from alembic import command

    from careerhub.core.migrate import _config

    board, search = merged(session)
    store_jobs(
        session, board, [item("Acme Robotics", 1, "Engineer"), item("Acme Robotics", 7, "Pilot")]
    )
    pilot = session.scalars(select(Job).where(Job.external_id == "7")).one()
    right, pilot.dedupe_key = pilot.dedupe_key, dedupe_key("Acme Robotics", "Pilot", "Boston")
    session.commit()
    engine = session.get_bind()
    config = _config()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "a4d27c81e6b3")
    migrate(engine)  # type: ignore[arg-type]
    session.expire_all()
    assert pilot.dedupe_key == right
    store_jobs(session, search, [item("Acme Robotics", "m7", "Pilot")], partial=True)
    assert shown(session).count(("Pilot", "Acme")) == 1


@pytest.mark.parametrize("newest_first", [True, False])
def test_two_openings_stay_two_when_one_was_added_by_link(
    session: Session, newest_first: bool
) -> None:
    add_job(session, LEVER["hostedUrl"], "Acme Robotics", client=boards("lever"))
    board = source(session, "lever", "Acme Robotics")
    second = {**LEVER, "id": "bbbb-2", "hostedUrl": "https://jobs.lever.co/acmerobotics/bbbb-2"}
    listing = [lever.normalize(p, "Acme Robotics") for p in (second, LEVER)]
    store_jobs(session, board, listing if newest_first else listing[::-1])
    assert len(shown(session)) == 2


@pytest.mark.parametrize("newest_first", [True, False])
def test_the_job_you_added_stays_open_when_the_other_opening_ends(
    session: Session, newest_first: bool
) -> None:
    """Also when a search site had the job first, so yours is a copy of that one."""
    found = NormalizedJob("Acme Robotics", "m1", "Engineer", "https://m.x/1", "Boston, MA", "t")
    store_jobs(session, source(session, "themuse", "The Muse"), [found], partial=True)
    mine = add_job(session, LEVER["hostedUrl"], "Acme Robotics", client=boards("lever")).job
    board = source(session, "lever", "Acme Robotics")
    second = {**LEVER, "id": "bbbb-2", "hostedUrl": "https://jobs.lever.co/acmerobotics/bbbb-2"}
    listing = [lever.normalize(p, "Acme Robotics") for p in (second, LEVER)]
    store_jobs(session, board, listing if newest_first else listing[::-1])
    store_jobs(session, board, [lever.normalize(LEVER, "Acme Robotics")])
    session.expire_all()
    assert mine.status != "closed"
