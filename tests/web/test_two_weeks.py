"""Faults found by using the app in a browser for two weeks of daily work, as tests."""

from __future__ import annotations

import re
from datetime import timedelta

import test_plan_tab
from sqlalchemy.orm import Session
from test_plan_tab import web
from test_reactions import TOKEN, post
from test_today import add_job

from careerhub.core.models import Interaction, Person, utcnow
from careerhub.modules.jobs.applications import track
from careerhub.web.browse_view import PAGE_SIZE

session = test_plan_tab.session  # the fixture


def titles(page: str) -> list[str]:
    return re.findall(r'<a href="/jobs/(\d+)">', page)


def test_the_next_page_skips_no_job_after_reactions_on_this_one(session: Session) -> None:
    for number in range(PAGE_SIZE + 10):
        add_job(session, number, 90 - number)
    client = web(session)
    first = client.get("/browse?reacted=hide").text
    waiting = titles(client.get("/browse?reacted=hide&page=2").text)
    for job_id in titles(first)[:4]:
        post(client, f"/jobs/{job_id}/react", "reaction=interested", htmx=True)
    link = re.search(r'href="([^"]+)" rel="next"', first)
    assert link
    assert titles(client.get(link[1].replace("&amp;", "&")).text) == waiting
    # a new search leaves them out again
    assert titles(client.get("/browse?reacted=hide").text)[0] == titles(first)[4]


def test_opening_the_link_again_keeps_the_first_tab_working(session: Session) -> None:
    client = web(session)
    before = re.search(r'name="csrf" value="([^"]+)"', client.get("/today").text)
    client.get(f"/?t={TOKEN}")  # the same link in a second tab
    after = re.search(r'name="csrf" value="([^"]+)"', client.get("/today").text)
    assert before and after and before[1] == after[1]


def test_a_refused_form_says_how_to_keep_what_was_typed(session: Session) -> None:
    client = web(session)
    refused = post(client, "/profile/you", "name=Sam", token="from-an-old-session")
    assert refused.status_code == 403
    assert "Reload" not in refused.text and "press Back" in refused.text
    # Chromium puts typed text back on Back only without this
    form = client.get("/profile/you").text
    assert 'autocomplete="off"' not in form.split('action="/profile/you"')[1]


def test_saving_one_contact_swaps_only_its_row(session: Session) -> None:
    person = Person(full_name="Ben Example")
    session.add(person)
    session.flush()
    contact = Interaction(
        person_id=person.id, occurred_at=utcnow(), channel="call", follow_up_due=utcnow()
    )
    session.add(contact)
    session.commit()
    client = web(session)
    page = client.get("/contacts").text
    assert f'<tr id="person-{person.id}"' in page and f'hx-post="/people/{person.id}"' in page
    page = client.get("/interactions").text
    assert f'<tr id="contact-{contact.id}"' in page
    assert f'hx-post="/interactions/{contact.id}/done"' in page


def test_the_fields_of_a_tracker_row_have_ids_so_the_focus_survives_a_save(
    session: Session,
) -> None:
    row = track(session, add_job(session, 1, 90).id, "interested").id
    page = web(session).get("/tracker").text
    for name in ("status", "follow", "next", "save"):
        assert f'id="{name}-{row}"' in page


def test_the_filter_forms_show_the_filters_of_the_list_after_back(session: Session) -> None:
    client = web(session)
    for path in ("/browse", "/tracker"):
        form = re.search(rf'<form method="get" action="{path}"[^>]*>', client.get(path).text)
        assert form and 'autocomplete="off"' in form[0]


def test_skipped_postings_stay_skipped_after_a_label(session: Session) -> None:
    jobs = [add_job(session, number, 90 - number) for number in range(3)]
    client = web(session)
    page = client.get("/browse/label?skip=1").text
    assert f'name="job" value="{jobs[1].id}"' in page
    fields = "&".join(
        f"{name}={value}" for name, value in re.findall(r'name="(job|skip)" value="(\d+)"', page)
    )
    reply = post(client, "/browse/label", f"{fields}&label=okay&reason=")
    assert f'name="job" value="{jobs[2].id}"' in client.get(reply.headers["location"]).text


def test_more_follow_ups_leads_to_where_they_are(session: Session) -> None:
    person = Person(full_name="Ben Example")
    session.add(person)
    session.flush()
    now = utcnow()
    for number in range(8):
        session.add(
            Interaction(
                person_id=person.id, occurred_at=now, channel="call",
                follow_up_due=now - timedelta(days=2, hours=number),
            )
        )  # fmt: skip
    session.commit()
    page = web(session).get("/today").text
    assert '<a href="/interactions">+3 more overdue</a>' in page


def test_a_reaction_on_a_jobs_page_leaves_its_link_and_score(session: Session) -> None:
    job = add_job(session, 1, 90)
    page = web(session).get(f"/jobs/{job.id}").text
    swapped = page.split('<article class="card job">')[1].split("</article>")[0]
    assert "hx-post" in swapped and "Fit score" not in swapped
