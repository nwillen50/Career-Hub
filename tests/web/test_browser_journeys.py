"""Faults found by whole journeys in a real browser (CH-354). Invented people and jobs."""

from __future__ import annotations

from pathlib import Path

import pytest
import test_plan_tab
from sqlalchemy.orm import Session
from test_plan_tab import web
from test_reactions import post
from test_today import add_job

from careerhub.core.models import Application, Job, Source
from careerhub.modules.jobs.applications import track
from careerhub.modules.jobs.filters import _location_ok, _with_plain_places
from careerhub.profile.files import load_preferences

session = test_plan_tab.session  # the fixture


def test_today_does_not_claim_you_handled_jobs_of_a_stopped_source(session: Session) -> None:
    first, second = add_job(session, 1, 90), add_job(session, 2, 80)
    source = session.get(Source, first.source_id)
    assert source is not None and second.source_id == source.id
    track(session, first.id, "interested")
    client = web(session)
    assert second.title in client.get("/today").text
    post(client, f"/sources/{source.id}/disable", "")
    session.expire_all()
    assert session.get(Source, source.id).status == "disabled"  # type: ignore[union-attr]
    assert session.get(Job, second.id) is not None  # it is hidden, and nobody dealt with it
    assert "You have dealt with every ranked job" not in client.get("/today").text


@pytest.mark.parametrize(
    "typed", ["Anywhere", "anywhere in the US", "Anywhere (US)", "Remote anywhere"]
)
def test_anywhere_as_a_place_is_not_saved_as_a_town(
    session: Session, typed: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    client = web(session)
    version = client.get("/profile/rules").text.split('name="version" value="')[1].split('"')[0]
    post(client, "/profile/rules", f"version={version}&locations={typed.replace(' ', '+')}")
    preferences = load_preferences()  # refused with a message, or read as "no limit": both are fine
    if preferences is not None:
        rules = _with_plain_places(preferences.hard_constraints)
        assert _location_ok(rules, ["Boston, MA"], None)[0] is not False


def test_without_javascript_a_refused_tracker_row_says_why(session: Session) -> None:
    row = track(session, add_job(session, 1, 90).id, "interested").id
    body = "follow_up=0027-02-01&was_follow_up=&next_step=Call+Ben&was_next_step="
    answer = post(web(session), f"/applications/{row}", body)
    session.expire_all()
    saved = session.get(Application, row)
    assert saved is not None and saved.next_step is None  # nothing was saved...
    assert answer.status_code == 200 and "That date was not understood" in answer.text


def test_after_undo_you_can_react_again(session: Session) -> None:
    job = add_job(session, 1, 90)
    client = web(session)
    post(client, f"/jobs/{job.id}/react", "reaction=interested", htmx=True)
    undone = post(client, f"/jobs/{job.id}/undo", "", htmx=True).text
    assert "Reaction undone" in undone and "Role 1 at Acme" in undone  # which job the buttons mean
    assert 'value="applied"' in undone


def test_a_refused_change_keeps_what_was_typed_and_a_good_one_goes_back(session: Session) -> None:
    row = track(session, add_job(session, 1, 90).id, "interested").id
    client = web(session)
    bad = "follow_up=0027-02-01&was_follow_up=&next_step=Call+Ben&was_next_step="
    page = post(client, f"/applications/{row}", bad).text
    assert 'value="Call Ben"' in page and 'name="was_next_step" value=""' in page
    good = bad.replace("0027", "2027")
    assert post(client, f"/applications/{row}", good).status_code == 303


def test_a_town_that_starts_like_anywhere_is_a_place(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    client = web(session)
    version = client.get("/profile/rules").text.split('name="version" value="')[1].split('"')[0]
    post(client, "/profile/rules", f"version={version}&locations=Allston,+MA%0AAllen,+TX")
    preferences = load_preferences()
    assert preferences is not None
    assert preferences.hard_constraints.locations == ["Allston, MA", "Allen, TX"]
