"""What the second review of CH-340 found. Made-up data, no network."""

from __future__ import annotations

import pytest
import test_browse_labels_links
from sqlalchemy.orm import Session
from test_browse_labels_links import no_network, posting, rate, source

from careerhub import evalrun
from careerhub.core.models import Job
from careerhub.core.settings import load_settings
from careerhub.evalrun import SavedPart, compare
from careerhub.llm import Router
from careerhub.modules.jobs.careers_page import find_board_in_page
from careerhub.modules.jobs.labeling import labels_path
from careerhub.modules.jobs.manual import add_job, find_by_link
from careerhub.modules.jobs.rank_evals import LabeledPosting, RankingReport, _measure
from careerhub.modules.jobs.store import store_jobs
from careerhub.profile.models import ProfileDoc
from careerhub.profile.rubric import Criterion, Rubric
from careerhub.web.browse_view import BrowseQuery, gather_browse

session = test_browse_labels_links.session
LINKEDIN = "https://www.linkedin.com/jobs/view/4012345678"


@pytest.mark.parametrize(
    ("listed", "page_place"),
    [
        ("New York City", "New York, NY (Hybrid)"),
        ("New York City, NY", "New York, NY (Hybrid)"),
        ("NYC", "New York, NY (Hybrid)"),
        ("San Francisco Bay Area", "San Francisco, CA (On-site)"),
        ("Boston Office", "Boston, MA (On-site)"),
        ("HQ - Boston", "Boston, MA (On-site)"),
        ("SF", "San Francisco, CA (On-site)"),
        ("Cambridge", "Cambridge, MA"),
        ("Washington D.C.", "Washington, DC"),
    ],
)
def test_same_city_spelled_differently_is_not_added_twice(
    session: Session, listed: str, page_place: str
) -> None:
    store_jobs(session, source(session, "greenhouse", "Acme"), [posting("1", "Engineer", listed)])
    page = f"Engineer\nAcme · {page_place}\nAbout the job\nBuild robots."
    assert add_job(session, LINKEDIN, "Acme", "Engineer", page, no_network()).listed
    assert session.query(Job).count() == 1


def test_links_that_differ_after_the_hash_are_two_jobs(session: Session) -> None:
    base = "https://jobs.acme.example/#/job/"
    first = add_job(session, base + "101", "Acme", "Engineer", "Build robots.", no_network())
    assert find_by_link(session, base + "202") is None
    second = add_job(session, base + "202", "Acme", "Analyst", "Count robots.", no_network())
    assert second.job.id != first.job.id


def test_a_careers_page_with_a_european_lever_board_is_read() -> None:
    page = '<a href="https://jobs.eu.lever.co/acmerobots">Jobs</a>'
    assert find_board_in_page(page).board is not None


def test_a_card_that_says_80_is_not_81(session: Session) -> None:
    store_jobs(session, source(session, "lever", "Acme"), [posting("1", "Engineer", "Austin")])
    rate(session, session.query(Job).one(), 80.5)  # the card says 80
    assert gather_browse(session, BrowseQuery(min_score=81)).total == 0
    assert gather_browse(session, BrowseQuery(max_score=80)).total == 1


def test_the_worst_order_does_not_pass() -> None:
    cases = [
        LabeledPosting(id=f"c{n}", company="A", title="t", text="t", reason="r",
                       label="great" if n == 0 else "no")
        for n in range(9)
    ]  # fmt: skip
    report = RankingReport(total=9)
    _measure(report, cases, {c.id: float(n * 10) for n, c in enumerate(cases)})
    assert report.pair_accuracy == 0.0 and not report.passed


def test_a_run_from_before_the_change_is_not_shown_as_an_improvement(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same perfect order: the old code counted 3 "no" in ten places, the new one 0 in five."""
    cases = [
        LabeledPosting(id=f"c{n}", company="A", title="t", text="t", reason="r",
                       label="great" if n < 5 else "no")
        for n in range(8)
    ]  # fmt: skip
    report = RankingReport(total=8)
    _measure(report, cases, {c.id: float(100 - n * 10) for n, c in enumerate(cases)})
    labels_path().parent.mkdir(parents=True, exist_ok=True)
    labels_path().write_text("cases: []\n")
    doc = ProfileDoc(name="Jane Sample")
    rubric = Rubric(version=1, criteria=[Criterion(name="field", weight=1, description="d")])
    for name, value in (
        ("load_profile_doc", lambda: doc), ("load_rubric", lambda: rubric),
        ("load_labeled", lambda _: cases), ("routes_for", lambda *_: ["m"]),
        ("run_ranking_eval", lambda *_: report),
    ):  # fmt: skip
        monkeypatch.setattr(evalrun, name, value)
    plan = evalrun._plan_ranking(load_settings(), ("m",))
    assert not isinstance(plan, str)
    now = SavedPart("f", plan.run(Router([]), session).numbers)
    before = SavedPart("f", {**now.numbers, "no in top 10": 3.0})
    before.numbers.pop(f"no in top {report.top}", None)
    assert not any("3 last time, 0 now" in line for line in compare(now, before))


def test_following_a_company_on_levers_european_site_keeps_its_region(session: Session) -> None:
    page = '<a href="https://jobs.eu.lever.co/acmerobots">Jobs</a>'
    hit = find_board_in_page(page).board
    assert hit is not None and hit.url == "https://jobs.eu.lever.co/acmerobots"
    assert hit.config == {"board": "acmerobots", "region": "eu"}
