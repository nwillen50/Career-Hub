"""What a person meets on whole journeys through the web app (CH-370). Made-up data."""

from __future__ import annotations

from datetime import timedelta

import pytest
import test_plan_tab
from sqlalchemy.orm import Session
from test_plan_tab import web
from test_reactions import FORM, ORIGIN, csrf, post
from test_today import add_job

from careerhub.core.models import Application, utcnow
from careerhub.modules.jobs.applications import set_follow_up, track
from careerhub.modules.proposals import PreferenceChange, propose
from careerhub.web.answers import MAX_KEPT, KeptAnswers

session = test_plan_tab.session  # the fixture


@pytest.fixture(autouse=True)
def own_folder(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "profile").mkdir(exist_ok=True)
    (tmp_path / "profile" / "profile.md").write_text("---\nname: Jane Sample\n---\n")


@pytest.mark.parametrize("decision", ["accept", "reject"])
def test_deciding_on_a_suggestion_stays_in_the_conversation_about_that_job(
    session: Session, decision: str
) -> None:
    job = add_job(session, 1, 90)
    wanted = PreferenceChange(key="excluded_title_words", action="add", value="sales")
    suggestion = propose(session, wanted)
    client = web(session)
    # As the browser does: send the form that the page about this job shows.
    page = client.get(f"/conversation?job={job.id}").text
    form = page.split(f'action="/proposals/{suggestion.id}/{decision}"')[1].split("</form>")[0]
    hidden = [part.split('"') for part in form.split('name="')[1:]]
    body = "&".join(f"{part[0]}={part[2]}" for part in hidden if part[0] != "csrf")
    answer = post(client, f"/proposals/{suggestion.id}/{decision}", body)
    after = client.get(answer.headers["location"]).text
    assert f'name="job" value="{job.id}"' in after  # the next question is about the same job


def test_marking_interested_says_when_the_tracker_still_says_applied(session: Session) -> None:
    """Pressed Applied by mistake, too late for Undo, so they press Interested to put it right."""
    job = add_job(session, 1, 90)
    client = web(session)
    post(client, f"/jobs/{job.id}/react", "reaction=applied", htmx=True)
    answer = post(client, f"/jobs/{job.id}/react", "reaction=interested", htmx=True).text
    session.expire_all()
    assert session.query(Application).one().status == "applied"
    assert "Applied" in answer or "Tracker" in answer


def test_marking_not_interested_says_when_the_job_stays_in_the_tracker(session: Session) -> None:
    job = add_job(session, 1, 90)
    set_follow_up(session, track(session, job.id, "interested").id, utcnow() - timedelta(days=1))
    client = web(session)
    path = f"/jobs/{job.id}/react?reason=level"
    answer = post(client, path, "reaction=not_interested", htmx=True).text
    today = client.get("/today?section=followups").text
    assert "Follow up on your application" not in today or "Tracker" in answer


def test_a_suggestion_that_scores_jobs_again_says_so_as_the_rules_form_does(
    session: Session,
) -> None:
    propose(session, PreferenceChange(key="locations", action="add", value="Seattle, WA"))
    client = web(session)
    assert "score jobs again" in client.get("/profile/rules").text
    assert "again on the next nightly run" in (page := client.get("/conversation").text) or (
        "score jobs again" in page
    )


def test_the_address_of_the_follow_page_opens_a_page(session: Session) -> None:
    job = add_job(session, 1, 90)
    answer = web(session).get(f"/jobs/{job.id}/track")
    assert "text/html" in answer.headers["content-type"], answer.text


def test_the_profile_shows_the_work_authorization_that_was_saved(session: Session) -> None:
    client = web(session)
    version = client.get("/profile/rules").text.split('name="version" value="')[1].split('"')[0]
    saved = post(
        client, "/profile/rules", f"version={version}&work_authorization=needs_sponsorship"
    )
    assert saved.status_code == 303
    assert "sponsor" in client.get("/profile").text


def test_a_refused_form_has_an_address_that_back_and_reload_can_show(session: Session) -> None:
    """Chrome shows an error page for Back to a page that answered a form, and the text was lost."""
    client = web(session)
    body = f"csrf={csrf(client)}&url=https%3A%2F%2Fjobs.example%2F1&company=Acme"
    sent = client.request("POST", "/add-job", headers={**ORIGIN, **FORM}, content=body)
    assert sent.status_code == 303 and sent.headers["location"].startswith("/add-job?shown=")
    for _ in range(2):  # Back, and then reload
        page = client.get(sent.headers["location"])
        assert page.status_code == 200 and 'value="Acme"' in page.text
        assert page.headers["cache-control"] == "no-store"


def test_a_kept_page_belongs_to_its_session_and_ends_with_it(session: Session) -> None:
    client, other = web(session), web(session)
    body = f"csrf={csrf(client)}&url=https%3A%2F%2Fjobs.example%2F1&company=Secretco"
    where = client.request("POST", "/add-job", headers={**ORIGIN, **FORM}, content=body).headers[
        "location"
    ]
    assert "Secretco" not in other.get(where).text
    assert "Secretco" not in client.get(where.replace("/add-job", "/browse")).text
    post(client, "/session/end", "")
    assert "Secretco" not in client.get(where).text


def test_only_the_newest_answers_are_kept() -> None:
    answers = KeptAnswers()
    links = [answers.keep("s", "/a", b"page") for _ in range(MAX_KEPT + 1)]
    keys = [link.partition("=")[2] for link in links]
    assert answers.find("s", "/a", keys[0]) is None and answers.find("s", "/a", keys[-1]) == b"page"


def test_the_jobs_own_page_changes_with_the_reaction(session: Session) -> None:
    job = add_job(session, 1, 90)
    client = web(session)
    headers = {**ORIGIN, **FORM, "hx-request": "true"}
    here = f"http://127.0.0.1:8765/jobs/{job.id}"
    body = f"csrf={csrf(client)}&reaction=applied"
    path = f"/jobs/{job.id}/react"
    page = client.post(path, headers={**headers, "hx-current-url": here}, content=body).text
    assert "in your Tracker: Applied" in page and 'hx-swap-oob="true"' in page
    # Today has no such lines to change.
    today = here.replace(f"/jobs/{job.id}", "/today")
    page = client.post(path, headers={**headers, "hx-current-url": today}, content=body).text
    assert "hx-swap-oob" not in page


def test_a_plain_reaction_says_nothing_about_the_tracker(session: Session) -> None:
    job = add_job(session, 1, 90)
    answer = post(web(session), f"/jobs/{job.id}/react", "reaction=interested", htmx=True).text
    assert "Marked" in answer and "Tracker" not in answer
