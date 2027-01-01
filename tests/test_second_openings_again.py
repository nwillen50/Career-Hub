"""Two openings, reposts and boards in the orders CH-357 to CH-360 left out (CH-361). Made up."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.cli import _add_job, _sources_add
from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Job, PlanBlock, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import LLMRequest, LLMResponse, Router
from careerhub.llm.provider import Destination
from careerhub.modules.jobs import NormalizedJob, store_jobs
from careerhub.modules.jobs.applications import track
from careerhub.modules.jobs.find_boards import find_boards
from careerhub.modules.jobs.rank_evals import LabeledPosting, run_ranking_eval
from careerhub.modules.jobs.sources import reject_source
from careerhub.modules.jobs.store import only_visible_copies
from careerhub.modules.jobs.targets import Target
from careerhub.modules.plan.kept import set_done
from careerhub.modules.plan.weekly import build_tasks
from careerhub.profile.models import HardConstraints, Preferences, ProfileDoc
from careerhub.profile.rubric import Rubric
from careerhub.web.today import gather_today

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def source(session: Session, kind: str, name: str = "Acme") -> Source:
    row = Source(kind=kind, name=name, url=f"https://{kind}.example/{name}", status="approved")
    session.add(row)
    session.commit()
    return row


def listing(session: Session, where: Source, day: int, *ids: str) -> None:
    items = [
        NormalizedJob("Acme", n, "Engineer", f"https://e.x/{n}", "Boston, MA", f"Text {n}")
        for n in ids
    ]
    store_jobs(
        session, where, items, now=NOW + timedelta(days=day), partial=where.kind == "themuse"
    )
    for job in session.scalars(select(Job)):
        if not session.scalars(select(Assessment).where(Assessment.job_id == job.id)).first():
            session.add(
                Assessment(job_id=job.id, filter_passed=True, fit_score=80, explanation="F")
            )
    session.commit()


def cards(session: Session) -> set[str]:
    query = only_visible_copies(select(Job.external_id).where(Job.status != "closed"))
    return {str(name) for name in session.scalars(query)}


def by_id(session: Session, name: str) -> Job:
    return session.scalars(select(Job).where(Job.external_id == name)).one()


def test_ended_opening_leaves_no_card_when_the_search_site_had_both_first(
    session: Session,
) -> None:
    muse, board = source(session, "themuse"), source(session, "greenhouse")
    listing(session, muse, 0, "m1", "m2")
    listing(session, board, 1, "b1", "b2")
    assert cards(session) == {"m1", "m2"}
    assert by_id(session, "b2").duplicate_of_id == by_id(session, "m2").id
    listing(session, board, 2, "b2")
    listing(session, muse, 2, "m1", "m2")
    assert cards(session) == {"m2"}


def test_ended_opening_leaves_no_card_when_the_board_had_both_first(session: Session) -> None:
    """Control: the same with the board first works since CH-345."""
    muse, board = source(session, "themuse"), source(session, "greenhouse")
    listing(session, board, 0, "b1", "b2")
    listing(session, muse, 1, "m1", "m2")
    listing(session, board, 2, "b2")
    listing(session, muse, 2, "m1", "m2")
    assert cards(session) == {"b2"}


def test_ended_opening_with_two_muse_searches(session: Session) -> None:
    muse, other = source(session, "themuse"), source(session, "themuse", "Second")
    board = source(session, "greenhouse")
    listing(session, muse, 0, "m1")
    store_jobs(
        session,
        other,
        [NormalizedJob("Acme", "n1", "Engineer", "https://e.x/m1", "Boston, MA", "T")],
        now=NOW,
        partial=True,
    )
    listing(session, board, 1, "b1", "b2")
    assert cards(session) == {"m1", "b2"}
    listing(session, board, 2, "b2")
    assert cards(session) == {"b2"}
    listing(session, muse, 2)  # the first search no longer has it; the second still does
    assert by_id(session, "m1").status == "closed"
    assert cards(session) == {"b2"}


def test_repost_of_a_repost_you_wanted_is_shown(session: Session) -> None:
    board = source(session, "greenhouse")
    listing(session, board, 0, "b1")
    track(session, by_id(session, "b1").id, "rejected", now=NOW)
    listing(session, board, 1)
    listing(session, board, 2, "b2")
    track(session, by_id(session, "b2").id, "interested", now=NOW)
    listing(session, board, 3)
    listing(session, board, 4, "b3")
    assert [e.job_id for e in gather_today(session).jobs] == [by_id(session, "b3").id]


class Model:
    """Reads "Robot Summer" as an internship and scores everything 9 of 10."""

    name = "m"
    model = "m-1"
    destination = Destination.LOCAL
    trains_on_data = False

    def complete(self, request: LLMRequest) -> LLMResponse:
        if "extract structured facts" in request.prompt:
            level = "internship" if "Robot Summer" in request.prompt else "new_grad"
            return LLMResponse(text=json.dumps({"level": level}), provider="m", model="m-1")
        rated = [{"name": "field", "score": 9, "reason": "r"}]
        answer = json.dumps({"criteria": rated, "explanation": "ok"})
        return LLMResponse(text=answer, provider="m", model="m-1")


def test_a_shown_internship_beats_a_filtered_posting_in_the_eval(session: Session) -> None:
    def case(name: str, title: str, place: str, label: str) -> LabeledPosting:
        return LabeledPosting.model_validate(
            {"id": name, "company": name, "title": title, "location": place,
             "text": "We hire.", "label": label, "reason": "r"}
        )  # fmt: skip

    rubric = Rubric.model_validate(
        {"version": 1, "criteria": [{"name": "field", "weight": 1, "description": "Right."}]}
    )
    rules = HardConstraints(locations=["Boston, MA"])
    report = run_ranking_eval(
        session, Router([Model()]),
        [case("a", "Robot Summer", "Boston, MA", "great"),
         case("b", "Sales Lead", "Austin, TX", "no")],
        ProfileDoc(name="Robin Sample"), rubric, rules, ["m"], ["m"],
        Preferences(internship_rank_penalty=10, hard_constraints=rules),
    )  # fmt: skip
    assert report.great_filtered_out == [] and report.unscored == []
    assert report.pair_accuracy == 1.0, report.summary()


def test_rejected_board_with_capitals_is_not_found_again(session: Session) -> None:
    _sources_add(session, "ashby", "Northwind", "https://jobs.ashbyhq.com/Northwind")
    reject_source(session, session.scalars(select(Source)).one().id)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.lower() == "/posting-api/job-board/northwind":
            job = {"id": "1", "title": "Analyst", "descriptionPlain": "Northwind insures farms."}
            return httpx.Response(200, json={"jobs": [job]})
        return httpx.Response(404)

    targets = [Target(name="Northwind", enabled=True, board_kind="ashby", board="Northwind")]
    http = httpx.Client(transport=httpx.MockTransport(answer))
    report = find_boards(session, targets, http, sleep=lambda _: None)
    assert not report.found, report.found


def test_piped_text_is_read_before_calling_a_job_known(session: Session, capsys: Any) -> None:
    board = source(session, "lever")
    job = NormalizedJob("Acme", "1", "Data Analyst", "https://jobs.lever.co/acme/1", "Boston, MA")
    store_jobs(session, board, [job], now=NOW)
    board.status = "approved"
    session.commit()
    _add_job(
        session, "https://www.linkedin.com/jobs/view/4012345678",
        ["--company", "Acme", "--title", "Data Analyst"],
        httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))),
        stdin=io.StringIO("Data Analyst\nAcme\nAustin, TX\nWork with our data team."),
    )  # fmt: skip
    assert "Nothing added" not in capsys.readouterr().out


def test_finishing_one_opening_in_the_plan_keeps_the_other_planned(session: Session) -> None:
    listing(session, source(session, "themuse"), 0, "m1")
    listing(session, source(session, "greenhouse"), 1, "b1", "b2")
    first, second = by_id(session, "m1"), by_id(session, "b2")
    track(session, first.id, "interested", now=NOW)
    now = NOW + timedelta(days=2)
    block = PlanBlock(
        kind="apply", job_id=second.id, title="Apply", starts_at=now, ends_at=now,
        kept_at=now, plan_until=now + timedelta(days=7),
    )  # fmt: skip
    session.add(block)
    session.commit()
    assert first.id in [t.job_id for t in build_tasks(session, UTC, now=now) if t.kind == "apply"]
    assert set_done(session, block.id, True, now)
    planned = [t.job_id for t in build_tasks(session, UTC, now=now) if t.kind == "apply"]
    assert planned == [first.id]


def test_a_later_repost_turned_down_settles_what_follows(session: Session) -> None:
    board = source(session, "greenhouse")
    for day, name, status in (
        (0, "b1", "rejected"),
        (2, "b2", "interested"),
        (4, "b3", "rejected"),
    ):
        listing(session, board, day, name)
        track(session, by_id(session, name).id, status, now=NOW)
        listing(session, board, day + 1)
    listing(session, board, 6, "b4")
    assert gather_today(session).jobs == []
