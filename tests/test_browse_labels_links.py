"""Browse, labels and evals, adding a job, and following a company (CH-340). Made-up data."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

from careerhub.cli import _sources_add
from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.evalrun import SavedPart, compare
from careerhub.llm import LLMRequest, LLMResponse, Router
from careerhub.llm.provider import Destination
from careerhub.modules.jobs import careers_page
from careerhub.modules.jobs.extract import build_request
from careerhub.modules.jobs.labeling import labels_path, next_to_label, save_label
from careerhub.modules.jobs.lever import fetch_lever
from careerhub.modules.jobs.manual import add_job, classify, find_by_link
from careerhub.modules.jobs.rank_evals import LabeledPosting, load_labeled, run_ranking_eval
from careerhub.modules.jobs.sources import approve_source
from careerhub.modules.jobs.store import NormalizedJob, store_jobs
from careerhub.profile.models import HardConstraints, ProfileDoc
from careerhub.profile.rubric import Criterion, Rubric
from careerhub.web.browse_view import BrowseQuery, gather_browse

AUSTIN = "Austin, TX"


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def source(session: Session, kind: str, name: str, board: str = "acme") -> Source:
    row = Source(
        kind=kind, name=name, url=f"https://{kind}/{board}", status="approved",
        config={"board": board},
    )  # fmt: skip
    session.add(row)
    session.commit()
    return row


def posting(n: str, title: str, place: str | None, text: str = "t") -> NormalizedJob:
    return NormalizedJob("Acme", n, title, f"https://acme.example/{n}", place, text)


def rate(session: Session, job: Job, score: float | None, passed: bool = True) -> None:
    session.add(Assessment(job_id=job.id, filter_passed=passed, fit_score=score, explanation="x"))
    session.commit()


def no_network() -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(404)))


# --- Adding a job


def test_pasting_an_opening_in_another_city_is_not_called_the_one_in_the_list(
    session: Session,
) -> None:
    store_jobs(session, source(session, "greenhouse", "Acme"), [posting("1", "Engineer", AUSTIN)])
    link = "https://www.linkedin.com/jobs/view/4012345678"
    page = "Engineer\nAcme · Boston, MA (On-site)\nAbout the job\nBuild robots in Boston."
    result = add_job(session, link, "Acme", "Engineer", page, no_network())
    assert not result.listed


def test_a_boards_own_link_is_known_with_tracking_added(session: Session) -> None:
    """Many Greenhouse boards list their jobs at the company's own address."""
    own = "https://acme.example/careers?gh_jid=101"
    item = NormalizedJob("Acme", "101", "Engineer", own, AUSTIN, "t")
    store_jobs(session, source(session, "greenhouse", "Acme"), [item])
    assert add_job(session, own, client=no_network()).listed
    assert add_job(session, f"{own}&gh_src=abc123&utm_source=x", client=no_network()).listed


@pytest.mark.parametrize(
    "url",
    [
        "https://boards.greenhouse.io/embed/job_app?for=acme&token=101",
        "https://jobs.eu.lever.co/acme/11111111-aaaa-bbbb-cccc-000000000001",
    ],
)
def test_other_real_forms_of_a_posting_address_are_read(url: str) -> None:
    assert classify(url) is not None


def test_the_job_found_by_its_link_is_the_one_that_is_shown(session: Session) -> None:
    store_jobs(session, source(session, "themuse", "Muse"), [posting("m", "Engineer", AUSTIN)])
    link = "https://boards.greenhouse.io/acme/jobs/101"
    item = NormalizedJob("Acme", "101", "Engineer", link, AUSTIN, "t")
    store_jobs(session, source(session, "greenhouse", "Acme"), [item])
    (card,) = gather_browse(session, BrowseQuery()).cards
    found = add_job(session, link, client=no_network())
    assert found.listed and found.job.id == card.entry.job_id  # only that one is ever scored


# --- Following a company


def test_a_lever_board_in_europe_can_be_followed(session: Session) -> None:
    assert _sources_add(session, "lever", "Acme", "https://jobs.eu.lever.co/acme") == 0
    board = approve_source(session, session.query(Source).one().id)
    asked: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        return httpx.Response(200, json=[])

    fetch_lever(board, httpx.Client(transport=httpx.MockTransport(reply)))
    assert asked == ["api.eu.lever.co"]


def test_a_careers_page_that_moves_to_www_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(careers_page, "resolve_host", lambda _: ["93.184.216.34"])

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.host == "acme.example":
            return httpx.Response(
                301, headers={"location": f"https://www.acme.example{request.url.path}"}
            )
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        return httpx.Response(200, text='<a href="https://jobs.lever.co/acmerobots">Jobs</a>')

    http = httpx.Client(transport=httpx.MockTransport(reply))
    result = careers_page.read_careers_page("https://acme.example/careers", http)
    assert result.board is not None and result.board.token == "acmerobots"


# --- Labels and evals


class Scorer:
    """Scores by the first word of the title, and says little else."""

    name, model, destination, trains_on_data = "m", "m-1", Destination.LOCAL, False

    def complete(self, request: LLMRequest) -> LLMResponse:
        answer: dict[str, Any] = {"level": "unknown"}
        if "extract structured facts" not in request.prompt:
            score = 9 if "Robot Engineer" in request.prompt else 1
            answer = {"criteria": [{"name": "field", "score": score, "reason": "r"}]}
            answer["explanation"] = "ok"
        return LLMResponse(text=json.dumps(answer), provider=self.name, model=self.model)


def test_a_perfect_order_passes_with_few_good_postings(session: Session) -> None:
    cases = [
        LabeledPosting(
            id=f"{label}{n}", company="Acme", title=title, text=f"t {n}", label=label, reason="r"
        )
        for label, title, count in (("great", "Robot Engineer", 7), ("no", "Seller", 8))
        for n in range(count)
    ]  # type: ignore[arg-type]
    rubric = Rubric(version=1, criteria=[Criterion(name="field", weight=1, description="d")])
    report = run_ranking_eval(
        session, Router([Scorer()]), cases, ProfileDoc(name="Jane Sample"), rubric,
        HardConstraints(), ["m"], ["m"],
    )  # fmt: skip
    assert report.pair_accuracy == 1.0 and report.passed


def test_a_label_keeps_the_pay_at_the_end_of_a_long_posting(session: Session) -> None:
    text = "Build robots. " * 1000 + "\nCompensation: USD 60000 per year\nWorkplace: remote"
    store_jobs(session, source(session, "ashby", "Acme"), [posting("1", "Engineer", AUSTIN, text)])
    job = session.query(Job).one()
    assert "USD 60000" in build_request(job, "Acme").prompt  # what the nightly run reads
    save_label(job, "great", "")
    (case,) = load_labeled(labels_path())
    again = Job(title=case.title, location=case.location, raw_text=case.text)
    assert "USD 60000" in build_request(again, "Acme").prompt


def test_the_same_job_is_not_offered_again_after_its_label(session: Session) -> None:
    store_jobs(session, source(session, "themuse", "Muse"), [posting("m", "Engineer", AUSTIN)])
    store_jobs(session, source(session, "lever", "Acme"), [posting("1", "Engineer", AUSTIN)])
    first, copy = session.query(Job).order_by(Job.id)
    assert copy.duplicate_of_id == first.id
    rate(session, first, 80), rate(session, copy, 80)
    save_label(first, "great", "")
    first.status = "closed"
    session.commit()
    assert next_to_label(session) is None


def test_a_pair_that_could_not_be_scored_last_time_is_not_the_same() -> None:
    lines = compare(SavedPart("f", {"gap a": 9.0}), SavedPart("f", {}))
    assert "same as the last run" not in lines[0]


# --- Browse


def test_the_score_filter_agrees_with_the_score_on_the_card(session: Session) -> None:
    store_jobs(session, source(session, "lever", "Acme"), [posting("1", "Engineer", "Austin")])
    rate(session, session.query(Job).one(), 79.6)  # the card says 80
    assert gather_browse(session, BrowseQuery(min_score=80)).total == 1


def test_the_source_filter_finds_a_job_that_source_lists(session: Session) -> None:
    store_jobs(session, source(session, "themuse", "Muse"), [posting("m", "Engineer", AUSTIN)])
    board = source(session, "lever", "Acme")
    store_jobs(session, board, [posting("1", "Engineer", AUSTIN)])
    assert gather_browse(session, BrowseQuery(source=board.id)).total == 1


def test_other_links_to_one_site_are_other_jobs(session: Session) -> None:
    link = "https://acme.example/careers?gh_jid={}"
    item = NormalizedJob("Acme", "101", "Engineer", link.format(101), AUSTIN, "t")
    store_jobs(session, source(session, "greenhouse", "Acme"), [item])
    assert find_by_link(session, link.format(1010)) is None
    assert find_by_link(session, link.format(102) + "&utm_source=x") is None


def test_a_page_that_names_the_same_city_is_the_job_in_the_list(session: Session) -> None:
    store_jobs(session, source(session, "greenhouse", "Acme"), [posting("1", "Engineer", AUSTIN)])
    link = "https://www.linkedin.com/jobs/view/4012345678"
    page = "Engineer\nAcme · Austin, TX\nWe also have an office in Boston, MA."
    assert add_job(session, link, "Acme", "Engineer", page, no_network()).listed


def test_www_may_not_lead_to_this_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    where = {"acme.example": ["93.184.216.34"], "www.acme.example": ["127.0.0.1"]}
    monkeypatch.setattr(careers_page, "resolve_host", lambda host: where[host])
    asked: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(301, headers={"location": "https://www.acme.example/careers"})

    http = httpx.Client(transport=httpx.MockTransport(reply))
    result = careers_page.read_careers_page("https://acme.example/careers", http)
    assert result.problem and set(asked) == {"acme.example"}
