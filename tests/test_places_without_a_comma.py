"""Places typed without a comma, and what else a first week turned up (CH-341). Made-up data."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlencode

import pytest
import test_pipeline
import test_suggestions_and_notes
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_suggestions_and_notes import change, chat, make_job

from careerhub.core.models import Assessment, Company, Job
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.storage import session_factory
from careerhub.modules.jobs.filters import apply_filters
from careerhub.modules.jobs.places import parse_place
from careerhub.modules.jobs.several import looks_like_several
from careerhub.modules.proposals import accept, propose
from careerhub.pipeline import run_nightly
from careerhub.profile.files import load_preferences, preferences_path
from careerhub.profile.models import HardConstraints
from careerhub.web.app import create_app

env = test_pipeline.env  # a data folder with one approved board
session = test_suggestions_and_notes.session


def test_a_place_typed_without_its_comma_does_not_hide_every_job_there(env: Any) -> None:
    """ "Boston MA" in the Places box: the board's "Boston, MA" job is hidden the same night."""
    engine, _ = env
    app = create_app("t", 8765, lambda: True, session_factory(engine), InMemoryKeyStore())
    web = TestClient(app, base_url="http://127.0.0.1:8765")
    web.get("/?t=t")
    page = web.get("/profile/rules").text
    hidden = dict(re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', page))
    typed = {**hidden, "locations": "Boston MA\nNew York NY", "remote_ok": "yes",
             "hybrid_ok": "yes", "onsite_ok": "yes", "excluded_title_words": "senior"}  # fmt: skip
    reply = web.post(
        "/profile/rules",
        content=urlencode(typed),
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "origin": "http://127.0.0.1:8765",
        },
    )
    saved = load_preferences()
    if saved is None or not saved.hard_constraints.locations:
        assert "Nothing was saved" in reply.text  # asking about it is fine too
        return
    run_nightly(
        engine, InMemoryKeyStore(), test_pipeline.SETTINGS, test_pipeline.handler(),
        test_pipeline.NOW,
    )  # fmt: skip
    with session_factory(engine)() as session:
        job = session.scalars(select(Job).where(Job.title.like("ML Engineer%"))).one()
        result = session.scalars(select(Assessment).where(Assessment.job_id == job.id)).one()
        assert result.filter_passed, result.filter_results


def test_a_suggested_place_without_its_comma_does_not_hide_the_jobs_there(
    session: Session,
) -> None:
    preferences_path().write_text('hard_constraints:\n  locations: ["Boston, MA"]\n')
    accept(session, propose(session, change("locations", "add", "Austin TX")).id)
    saved = load_preferences()
    assert saved
    job = make_job(session, "Analyst", "Austin, TX")
    assert apply_filters(job, None, saved.hard_constraints).passed


@pytest.mark.parametrize(
    "blank",
    [
        {"key": "", "action": "", "value": ""},
        {"action": "none"},
        {"key": "none", "action": "none", "value": None},
    ],
)
def test_a_blank_suggestion_does_not_say_that_one_was_lost(
    session: Session, blank: dict[str, Any]
) -> None:
    """A small model fills in the form it was shown. Nobody asked for a change here."""
    answer, _ = chat(
        session, "Why is the first job first?", {"answer": "It is robotics.", "change": blank}
    )
    assert answer.text == "It is robotics."


@pytest.mark.parametrize(
    "line",
    [
        "Boston MA, New York NY",
        "Waltham, MA and Burlington, MA",
        "Waltham, MA, Burlington, MA",
    ],
)
def test_two_towns_that_each_name_their_state_are_seen_as_two(line: str) -> None:
    """Saved as one place, the jobs in the second town (or in both) are hidden."""
    assert looks_like_several("locations", line)


@pytest.mark.parametrize("line", ["Boston, MA, US", "Toronto, ON, CA", "Washington DC"])
def test_one_place_with_its_state_and_country_stays_one(line: str) -> None:
    assert not looks_like_several("locations", line)


@pytest.mark.parametrize(
    ("typed", "city", "region"),
    [
        ("Boston MA", "Boston", "MA"),
        ("boston ma", "Boston", "MA"),
        ("New York NY", "New York", "NY"),
        ("New York City NY", "New York City", "NY"),
        ("Washington DC", "Washington", "DC"),
        ("Boston Massachusetts", "Boston", "MA"),
        ("Durham North Carolina", "Durham", "NC"),
        ("Kansas City Missouri", "Kansas City", "MO"),
    ],
)
def test_a_state_is_read_without_its_comma(typed: str, city: str, region: str) -> None:
    place = parse_place(typed)
    assert (str(place.city).lower(), place.region, place.country) == (city.lower(), region, "US")


@pytest.mark.parametrize(
    "text",
    ["Northern California", "Port Washington", "Upstate New York", "Praia de", "Munich DE",
     "Rio de Janeiro", "San Francisco Bay Area", "Greater Boston Area", "Tel Aviv", "Bangalore IN"],
)  # fmt: skip
def test_other_places_are_read_as_before(text: str) -> None:
    assert parse_place(text).region is None and parse_place(text).city == text


@pytest.mark.parametrize("place", ["Boston Office", "Boston HQ", "Boston, MA"])
def test_boston_ma_keeps_what_boston_comma_ma_keeps(place: str) -> None:
    job = Job(title="Engineer", location=place, company=Company(name="Acme", name_key="acme"))
    assert apply_filters(job, None, HardConstraints(locations=["Boston, MA"])).passed
    assert apply_filters(job, None, HardConstraints(locations=["Boston MA"])).passed


@pytest.mark.parametrize("place", ["New York City NY", "Manhattan NY", "Brooklyn NY"])
def test_new_york_ny_keeps_what_new_york_comma_ny_keeps(place: str) -> None:
    job = Job(title="Engineer", location=place, company=Company(name="Acme", name_key="acme"))
    assert apply_filters(job, None, HardConstraints(locations=["New York, NY"])).passed
    assert apply_filters(job, None, HardConstraints(locations=["New York NY"])).passed


@pytest.mark.parametrize("place", ["Düsseldorf DE", "Leipzig DE"])
def test_a_german_city_is_not_hidden_from_someone_who_wants_germany(place: str) -> None:
    job = Job(title="Engineer", location=place, company=Company(name="Acme", name_key="acme"))
    assert apply_filters(job, None, HardConstraints(locations=["Germany"])).passed


@pytest.mark.parametrize(
    "text", ["Waltham MA", "Denver CO", "Atlanta GA", "Atlanta Georgia", "San Diego CA"]
)
def test_towns_in_states_that_share_a_code_or_name_are_still_read(text: str) -> None:
    assert parse_place(text).country == "US" and parse_place(text).region is not None


@pytest.mark.parametrize("text", ["Leipzig DE", "Kochi IN", "Tbilisi Georgia", "Baja California"])
def test_places_that_may_be_abroad_are_not_put_in_the_us(text: str) -> None:
    assert parse_place(text).country is None
