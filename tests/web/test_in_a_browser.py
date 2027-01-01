"""Faults seen by using the web app in a real browser (CH-334). Invented people and jobs."""

from __future__ import annotations

import re
from importlib import resources

import pytest
import test_plan_tab
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from test_design_tokens import contrast
from test_plan_tab import web
from test_reactions import post
from test_today import add_job

from careerhub.core.models import Application, Interaction, Person
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.storage import session_factory
from careerhub.modules.jobs.applications import track
from careerhub.web.app import create_app

session = test_plan_tab.session  # the fixture


def static(name: str) -> str:
    return resources.files("careerhub.web").joinpath("static", name).read_text("utf-8")


def test_commands_are_shown_as_code_without_backticks(session: Session) -> None:
    app = create_app(
        "t", 8765, lambda: True, session_factory(session.get_bind()), InMemoryKeyStore(),
        lambda: False,
    )  # fmt: skip
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    client.get("/?t=t")
    page = client.get("/get-started").text
    assert "<code>hub profile ready</code>" in page and "`" not in page


def test_the_keyboard_goes_on_where_a_button_was_pressed(session: Session) -> None:
    client = web(session)
    assert post(client, "/plan/keep", "").headers["location"] == "/plan#blocks-h"
    assert 'id="blocks-h"' in client.get("/plan").text


def test_a_refused_contact_edit_says_why_in_its_own_row(session: Session) -> None:
    person = Person(full_name="Ben Example")
    session.add(person)
    session.commit()
    page = post(web(session), f"/people/{person.id}", "email=nope&was_email=", htmx=True).text
    assert '<div id="note"></div>' in page  # said once, not also at the top
    row = page.split(f'<tr id="person-{person.id}"', 1)[1].split("</tr>", 1)[0]
    assert "does not look like an email" in row


@pytest.mark.parametrize("typed", ["0027-01-05", "0002-01-01"])
def test_a_follow_up_typed_with_a_two_digit_year_is_refused(session: Session, typed: str) -> None:
    row = track(session, add_job(session, 1, 90).id, "interested").id
    person = Person(full_name="Ben Example")
    session.add(person)
    session.commit()
    client = web(session)
    post(client, f"/applications/{row}", f"follow_up={typed}&was_follow_up=", htmx=True)
    post(client, "/interactions", f"person={person.id}&channel=email&follow_up={typed}")
    session.expire_all()
    saved = session.get(Application, row)
    assert saved is not None and saved.follow_up_due is None
    assert session.query(Interaction).filter(Interaction.follow_up_due.is_not(None)).count() == 0


def test_the_focus_ring_shows_on_the_header() -> None:
    light = static("tokens.css").split("@media", 1)[0]
    header = re.search(r"--header: (#\w+)", light)
    focus = re.search(r"--focus: (#\w+)", light)
    assert header and focus
    own = re.search(
        r"\.(?:tabs a|bar)[^{]*:focus-visible\s*{[^}]*var\(--([\w-]+)\)", static("app.css")
    )
    ring = re.search(rf"--{own[1]}: (#\w+)", light) if own else focus
    assert ring and contrast(ring[1], header[1]) >= 3


def test_the_link_of_a_new_job_comes_back_with_back(session: Session) -> None:
    form = web(session).get("/add-job").text.split('action="/add-job"')[1]
    assert 'autocomplete="off"' not in form  # Chromium restores typed text only without it


def test_a_refused_row_says_to_reload() -> None:
    message = static("problems.js").split("=== 403", 1)[1].split("} else", 1)[0]
    assert "reload" in message.lower()


def test_a_long_word_wraps_on_every_page() -> None:
    body = re.search(r"^body {[^}]*}", static("app.css"), re.M)
    assert body and "overflow-wrap" in body[0]
