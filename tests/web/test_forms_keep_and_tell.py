"""Back keeps the saved values, and a refused box says why beside it (CH-362). Invented data."""

from __future__ import annotations

import re
from importlib import resources

import pytest
import test_plan_tab
from a11y import contrast_ratio
from sqlalchemy.orm import Session
from test_plan_tab import web
from test_reactions import post
from test_today import add_job

from careerhub.core.models import Person
from careerhub.modules.jobs.applications import track

session = test_plan_tab.session  # the fixture


def ben(session: Session) -> int:
    person = Person(full_name="Ben Example")
    session.add(person)
    session.commit()
    return person.id


def tag_of(page: str, field_id: str) -> str:
    found = re.search(rf'<(?:input|textarea)[^>]* id="{field_id}"[^>]*>', page)
    assert found
    return found[0]


def test_the_sorted_column_is_announced(session: Session) -> None:
    """`aria-sort` counts only on the column heading itself, not on a link inside it."""
    track(session, add_job(session, 1, 90).id, "interested")
    page = web(session).get("/tracker?sort=status").text
    assert re.search(r"<th[^>]* aria-sort=", page)


def test_a_refused_tracker_date_is_tied_to_its_box(session: Session) -> None:
    row = track(session, add_job(session, 1, 90).id, "interested").id
    body = "follow_up=0027-02-01&was_follow_up="
    page = post(web(session), f"/applications/{row}", body, htmx=True).text
    assert "aria-describedby" in tag_of(page, f"follow-{row}")


def test_a_refused_phone_is_tied_to_its_box(session: Session) -> None:
    person = ben(session)
    page = post(web(session), f"/people/{person}", "phone=call+me&was_phone=", htmx=True).text
    assert "aria-describedby" in tag_of(page, f"phone-{person}")


def test_a_refused_follow_up_date_is_tied_to_its_box(session: Session) -> None:
    body = f"person={ben(session)}&channel=email&follow_up=0027-02-01"
    page = post(web(session), "/interactions", body).text
    assert "That date was not understood" in page
    assert "aria-describedby" in tag_of(page, "follow_up")


def test_your_own_words_are_never_taken_for_an_imported_tag(session: Session) -> None:
    person = ben(session)
    body = "how_known=Alumni:+rowing+club&was_how_known="
    page = post(web(session), f"/people/{person}", body, htmx=True).text
    assert "kept for imported lists" in page
    assert 'value="Alumni: rowing club"' in tag_of(page, f"known-{person}")
    session.expire_all()
    assert session.get_one(Person, person).how_known is None


def test_back_shows_what_is_saved_in_every_form_that_edits(session: Session) -> None:
    """The browser would put old values back over the page's own, and Save would store them."""
    ben(session)
    track(session, add_job(session, 1, 90).id, "interested")
    client = web(session)
    for path, action in (
        ("/tracker", "/applications/"), ("/contacts", "/people/"),
    ):  # fmt: skip
        form = re.search(rf'<form[^>]* action="{action}[^>]*>', client.get(path).text)
        assert form and 'autocomplete="off"' in form[0], path
    # Typed text has to come back there, so only what comes back untouched is kept fresh.
    rules = client.get("/profile/rules").text
    controls = re.findall(r'<select[^>]*>|<input type="checkbox"[^>]*>', rules)
    assert len(controls) == 4 and all('autocomplete="off"' in control for control in controls)


def test_enter_in_the_why_box_chooses_no_label(session: Session) -> None:
    job = add_job(session, 1, 90)
    client = web(session)
    page = client.get("/browse/label").text
    first = re.search(r'<button type="submit"[^>]*>', page[page.index('action="/browse/label"') :])
    assert first and "name=" not in first[0] and "hidden" in first[0]
    page = post(client, "/browse/label", f"job={job.id}&skip=0&reason=Not+for+me").text
    assert "Choose great, okay, or no." in page and 'value="Not for me"' in page


def test_a_refused_job_link_points_at_the_box_that_is_missing(session: Session) -> None:
    body = "url=https%3A%2F%2Fwww.linkedin.com%2Fjobs%2Fview%2F4012345678&company=Acme"
    page = post(web(session), "/add-job", body).text
    assert "aria-invalid" in tag_of(page, "add-title")
    assert "aria-invalid" not in tag_of(page, "add-company")


@pytest.mark.parametrize("mode", [0, 1], ids=["light", "dark"])
def test_the_edge_of_a_text_box_can_be_seen(mode: int) -> None:
    """WCAG 2.1 AA 1.4.11: the edge of a box you type in needs 3:1. Its fill is the card's."""
    css = (resources.files("careerhub.web") / "static" / "tokens.css").read_text(encoding="utf-8")
    edge = re.findall(r"--input-border: (#\w{6})", css)[mode]
    card = re.findall(r"--surface: (#\w{6})", css)[mode]
    assert contrast_ratio(edge, card) >= 3


def test_the_boxes_use_the_edge_that_can_be_seen() -> None:
    css = (resources.files("careerhub.web") / "static" / "app.css").read_text(encoding="utf-8")
    rules = re.findall(r"(?m)^(?:input, select|textarea) \{[^}]*\}", css)
    assert len(rules) == 2 and all("1px solid var(--input-border)" in rule for rule in rules)


def test_a_refused_reason_is_not_moved_to_another_posting(session: Session) -> None:
    first, second = add_job(session, 1, 90), add_job(session, 2, 80)
    client = web(session)
    shown = re.search(r'name="job" value="(\d+)"', client.get("/browse/label").text)
    assert shown and int(shown[1]) in (first.id, second.id)
    post(client, "/browse/label", f"job={shown[1]}&label=okay&reason=")  # in another tab
    page = post(client, "/browse/label", f"job={shown[1]}&reason=Only+that+one").text
    assert "Choose great, okay, or no." in page and "Only that one" not in page
