"""Good jobs that the filters hid, and the order of equal scores (CH-349). Made-up data."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
import test_pipeline
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from careerhub.core.models import Assessment, Base, Company, Job, Source
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.settings import Settings
from careerhub.core.storage import session_factory
from careerhub.modules.jobs import NormalizedJob, store_jobs
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import FilterResult, apply_filters, assess_filters, prefilter
from careerhub.modules.jobs.scoring import ranked_jobs
from careerhub.modules.jobs.store import only_visible_copies
from careerhub.pipeline import run_nightly, run_refresh
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints
from careerhub.web.browse_view import BrowseQuery, gather_browse

env = test_pipeline.env
NOW = datetime(2026, 12, 31, 14, 0, tzinfo=UTC)
YEAR_2027 = {"graduation_earliest": date(2027, 1, 1), "graduation_latest": date(2027, 12, 31)}


@pytest.fixture
def session(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = Session(engine)
    for kind in ("themuse", "greenhouse"):
        db.add(Source(kind=kind, name=kind, url=kind, status="approved"))
    db.commit()
    return db


def check(
    fields: dict[str, Any],
    rules: HardConstraints | None = None,
    me: Eligibility | None = None,
    text: str = "Build things.",
    title: str = "Software Engineer",
    place: str | None = "Boston, MA",
) -> FilterResult:
    job = Job(company=Company(name="Acme"), title=title, location=place, raw_text=text)
    return apply_filters(job, JobFields(**fields), rules or HardConstraints(), me)


@pytest.mark.parametrize(
    ("title", "text"),
    [
        ("Software Engineer, New Grad 2027", "Full-time roles start in summer 2027."),
        ("Software Engineer", "Our 2027 New Grad program starts in February and July 2027."),
        ("Software Engineer, New Grad", "This role is for the class of 2027."),
    ],
)
def test_a_2027_new_grad_job_is_not_hidden_from_a_december_2026_graduate(
    title: str, text: str
) -> None:
    """The prompt tells the model to answer 2027-01-01 to 2027-12-31 when no month is given."""
    me = Eligibility("bachelor", date(2026, 12, 1), "us_citizen")
    result = check(YEAR_2027, me=me, text=text, title=title)
    assert result.passed, result.reasons


def test_a_window_with_its_own_months_still_hides() -> None:
    """The control for the test above (passes today): the posting's own months count."""
    me = Eligibility("bachelor", date(2026, 12, 1), "us_citizen")
    text = "You graduate between January 2027 and December 2027."
    assert not check(YEAR_2027, me=me, text=text).passed


@pytest.mark.parametrize("latest", [date(2027, 3, 1), date(2027, 3, 20)])
def test_spring_2027_read_as_march_does_not_hide_a_may_graduate(latest: date) -> None:
    me = Eligibility("bachelor", date(2027, 5, 15), "us_citizen")
    window = {"graduation_earliest": date(2026, 12, 1), "graduation_latest": latest}
    result = check(window, me=me, text="You are graduating in Winter 2026 or Spring 2027.")
    assert result.passed, result.reasons


@pytest.mark.parametrize(
    ("wanted", "place"),
    [
        ("MA", "Boston, MA"),
        ("CA", "San Francisco, CA"),
        ("TX", "Austin, TX"),
        ("Seattle area", "Seattle, WA"),
        ("Greater Chicago", "Chicago, IL"),
    ],
)
def test_a_state_code_or_an_area_as_a_wanted_place_matches_its_jobs(
    wanted: str, place: str
) -> None:
    rules = HardConstraints(locations=[wanted])
    result = check({"locations": [place], "remote": "onsite"}, rules, place=place)
    assert result.passed, result.reasons


@pytest.mark.parametrize("run", ["refresh", "over budget"])
def test_a_job_nobody_could_read_yet_is_not_ruled_out_by_its_listed_place(
    env: Any, run: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`prefilter` says a model must read it first; the run then rules it out unread anyway."""
    engine, data = env
    (data / "profile" / "preferences.yaml").write_text(
        'hard_constraints: {locations: ["New York, NY"]}\n'
    )
    first = {**test_pipeline.BOARD["jobs"][0], "id": 1, "title": "Data Engineer"}
    first["location"] = {"name": "New York, NY"}
    second = {**first, "id": 3, "title": "Platform Engineer"}
    ours = {**first, "id": 2, "title": "Software Engineer, New Grad (SF or New York)"}
    ours["location"] = {"name": "San Francisco, CA"}
    # With money for one posting, the second one pauses reading before the night gets to ours.
    monkeypatch.setitem(test_pipeline.BOARD, "jobs", [first, second, ours])
    paid = {
        "name": "paid", "kind": "openai", "model": "m", "trains_on_data": False,
        "input_per_mtok": 1, "output_per_mtok": 1,
    }  # fmt: skip
    routes = {"extract": ["paid"], "score": ["paid"]}
    settings = Settings.model_validate(
        {"providers": [paid], "monthly_budget_usd": 0.5, "model_routes": routes}
    )
    store = InMemoryKeyStore()
    store.set("api-key-paid", "K")
    go = run_refresh if run == "refresh" else run_nightly
    go(engine, store, settings, test_pipeline.handler(tokens=1_000_000), NOW)
    with session_factory(engine)() as session:
        job = session.scalars(select(Job).where(Job.external_id == "2")).one()
        assert not job.structured_fields.get("fields")  # nobody read it
        rules = HardConstraints(locations=["New York, NY"])
        saved = session.scalars(select(Assessment).where(Assessment.job_id == job.id)).first()
        outcome = (saved.filter_passed, saved.filter_results) if saved else (True, {})
        assert prefilter(session, job, rules) is None  # "must be read first"
    assert outcome[0], outcome[1]


@pytest.mark.parametrize("board_place", ["San Francisco, CA; Boston, MA"])
def test_an_office_only_the_companys_board_lists_counts_on_the_shared_card(
    session: Session, board_place: str
) -> None:
    """The Muse had the job first with one office. The board's copy is linked to it and hidden."""
    muse, board = session.scalars(select(Source).order_by(Source.id)).all()
    role = "Software Engineer, New Grad"
    text = "Join our new grad program."
    seen = NormalizedJob("Acme", "m1", role, "https://m/1", "San Francisco, CA", text)
    own = NormalizedJob("Acme", "g1", role, "https://g/1", board_place, text)
    store_jobs(session, muse, [seen], now=NOW - timedelta(days=1), partial=True)
    store_jobs(session, board, [own], now=NOW)
    rules = HardConstraints(locations=["Boston, MA"])
    shown = []
    # As in the nightly run: only the visible copy is looked at.
    for job in session.scalars(only_visible_copies(select(Job).where(Job.status != "closed"))):
        if prefilter(session, job, rules) is None:
            shown.append(assess_filters(session, job, rules).filter_passed)
    assert any(shown), "the job in Boston is on no list"


@pytest.mark.parametrize(
    ("place", "rules"),
    [
        ("New York, NY; Remote", HardConstraints(hybrid_ok=False, onsite_ok=False)),
        ("New York, NY; Remote", HardConstraints(locations=["Boston, MA"])),
    ],
)
def test_a_job_listed_as_remote_too_is_not_hidden_when_read_as_hybrid(
    place: str, rules: HardConstraints
) -> None:
    """The mirror of CH-312: one word for "hybrid in New York, or fully remote"."""
    text = "Work hybrid from our New York office, or fully remote anywhere in the US."
    fields = {"locations": ["New York, NY"], "remote": "hybrid"}
    result = check(fields, rules, text=text, place=place)
    assert result.passed, result.reasons


def test_equal_scores_are_in_the_same_order_on_today_and_browse(session: Session) -> None:
    for number, days in enumerate((20, 1), start=1):
        when = NOW - timedelta(days=days)
        job = Job(
            company=Company(name=f"C{number}", name_key=f"c{number}"), source_id=1,
            external_id=str(number), title=f"Role {number}", url="u", dedupe_key=str(number),
            first_seen_at=when, last_seen_at=NOW,
        )  # fmt: skip
        session.add(job)
        session.flush()
        session.add(Assessment(job_id=job.id, filter_passed=True, fit_score=80.0))
    session.commit()
    today = [job.title for job, _ in ranked_jobs(session, 1, now=NOW)]
    browse = [card.entry.title for card in gather_browse(session, BrowseQuery(), NOW).cards]
    assert today == browse[:1]


@pytest.mark.parametrize(
    ("wanted", "place"),
    [
        ("Bay Area", "Austin, TX"),
        ("Greater Chicago Area", "Springfield, IL"),
        ("TX", "Boston, MA"),
        ("WA", "Portland, OR"),
        ("NY", "Newark, NJ"),
    ],
)
def test_a_plain_place_still_hides_what_is_elsewhere(wanted: str, place: str) -> None:
    rules = HardConstraints(locations=[wanted])
    assert not check({"locations": [place], "remote": "onsite"}, rules, place=place).passed


def test_your_own_names_for_an_area_still_count() -> None:
    rules = HardConstraints(
        locations=["Seattle area"], location_aliases={"Seattle area": ["Bellevue"]}
    )
    for place in ("Bellevue, WA", "Seattle, WA"):
        assert check({"locations": [place], "remote": "onsite"}, rules, place=place).passed


@pytest.mark.parametrize("place", ["Boston, MA (Hybrid Remote)", "Boston, MA; Hybrid Remote"])
def test_a_hybrid_job_elsewhere_is_still_hidden(place: str) -> None:
    rules = HardConstraints(locations=["New York, NY"])
    assert not check({"locations": ["Boston, MA"], "remote": "hybrid"}, rules, place=place).passed


def test_a_june_2026_graduate_is_still_outside_the_class_of_2027() -> None:
    me = Eligibility("bachelor", date(2026, 6, 1), "us_citizen")
    assert not check(YEAR_2027, me=me, text="For the class of 2027.").passed


def test_a_closed_copy_says_nothing_about_where_the_job_is(session: Session) -> None:
    muse, board = session.scalars(select(Source).order_by(Source.id)).all()
    seen = NormalizedJob("Acme", "m1", "Engineer", "https://m/1", "San Francisco, CA", "Join.")
    own = NormalizedJob(
        "Acme", "g1", "Engineer", "https://g/1", "San Francisco, CA; Boston, MA", ""
    )
    store_jobs(session, muse, [seen], now=NOW - timedelta(days=1), partial=True)
    store_jobs(session, board, [own], now=NOW)
    session.scalars(select(Job).where(Job.external_id == "g1")).one().status = "closed"
    session.commit()
    job = session.scalars(select(Job).where(Job.external_id == "m1")).one()
    assert prefilter(session, job, HardConstraints(locations=["Boston, MA"])) is not None


# --- What the second review found in the first version of these rules ---
def _onsite(wanted: str, place: str) -> FilterResult:
    job = Job(company=Company(name="Acme"), title="Engineer", location=place, raw_text="Build.")
    fields = JobFields(locations=[place], remote="onsite")
    return apply_filters(job, fields, HardConstraints(locations=[wanted]))


@pytest.mark.parametrize("place", ["Los Angeles, CA", "Los Angeles"])
def test_wanted_la_still_means_los_angeles(place: str) -> None:
    result = _onsite("LA", place)
    assert result.passed, result.reasons


@pytest.mark.parametrize("place", ["Washington, D.C.", "Washington"])
def test_wanted_dc_still_matches_washington(place: str) -> None:
    result = _onsite("DC", place)
    assert result.passed, result.reasons


@pytest.mark.parametrize(
    ("wanted", "place"), [("WA", "Washington, DC"), ("GA", "Tbilisi, Georgia")]
)
def test_a_state_code_does_not_match_another_place_of_that_name(wanted: str, place: str) -> None:
    assert not _onsite(wanted, place).passed


def test_a_march_limit_is_not_moved_by_a_spring_start_date() -> None:
    text = "You must graduate by March 2027. The role starts in Spring 2027."
    job = Job(company=Company(name="Acme"), title="Engineer", raw_text=text)
    fields = JobFields(graduation_latest=date(2027, 3, 31))
    me = Eligibility("bachelor", date(2027, 6, 15), "us_citizen")
    result = apply_filters(job, fields, HardConstraints(), me)
    assert not result.passed or any("graduat" in note for note in result.uncertain)


def test_an_area_may_name_its_state_too() -> None:
    assert _onsite("Seattle area, WA", "Seattle, WA").passed
    assert not _onsite("Greater Portland, ME", "Portland, OR").passed


def test_your_own_names_for_a_state_count() -> None:
    job = Job(company=Company(name="Acme"), title="Engineer", location="Springfield", raw_text="B.")
    rules = HardConstraints(locations=["MA"], location_aliases={"MA": ["Springfield"]})
    fields = JobFields(locations=["Springfield"], remote="onsite")
    assert apply_filters(job, fields, rules).passed
