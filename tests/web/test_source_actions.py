"""Approving job sources from System status (CH-240). Nothing is fetched; saved data only."""

from __future__ import annotations

import pytest
import test_status_page
from a11y import check_page
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from test_reactions import post
from test_status_page import web

from careerhub.core.models import Source
from careerhub.modules.jobs.sources import approved_sources, propose_source

session = test_status_page.session  # the same empty database


def press(client: TestClient, path: str, token: str | None = None) -> int:
    return int(post(client, path, "", token=token).status_code)


def test_a_proposed_source_is_approved_and_later_stopped(session: Session) -> None:
    source = propose_source(session, "lever", "Acme <b>", "https://jobs.lever.co/acme")
    client = web(session)
    html = client.get("/status").text
    assert 'aria-label="Approve: Acme &lt;b&gt;"' in html and "Reject" in html
    assert "hub sources approve" not in html  # no terminal needed
    assert check_page(html) == []
    assert press(client, f"/sources/{source.id}/approve") == 303
    session.expire_all()
    assert [s.id for s in approved_sources(session)] == [source.id]
    assert source.decided_at is not None
    assert "Stop using" in client.get("/status").text
    press(client, f"/sources/{source.id}/disable")
    session.expire_all()
    assert approved_sources(session) == []


@pytest.mark.parametrize(
    "status, decision, after",
    [
        ("proposed", "reject", "rejected"),
        ("rejected", "approve", "approved"),
        ("disabled", "approve", "approved"),
        ("proposed", "disable", "proposed"),  # not offered: an old page changes nothing
        ("approved", "reject", "approved"),
    ],
)
def test_only_the_choices_on_the_page_do_anything(
    session: Session, status: str, decision: str, after: str
) -> None:
    source = propose_source(session, "lever", "Acme", "https://jobs.lever.co/acme")
    source.status = status
    session.commit()
    assert press(web(session), f"/sources/{source.id}/{decision}") == 303
    session.expire_all()
    assert source.status == after


def test_a_wrong_token_an_unknown_source_and_a_manual_one_are_refused(session: Session) -> None:
    source = propose_source(session, "lever", "Acme", "https://jobs.lever.co/acme")
    manual = Source(kind="manual", name="Added by you", url="manual", status="disabled")
    session.add(manual)
    session.commit()
    client = web(session)
    assert press(client, f"/sources/{source.id}/approve", token="wrong") == 403
    assert press(client, "/sources/999/approve") == 404
    assert press(client, "/sources/0/approve") == 422
    assert press(client, f"/sources/{source.id}/delete") == 422
    press(client, f"/sources/{manual.id}/approve")
    session.expire_all()
    assert (source.status, manual.status) == ("proposed", "disabled")
    assert client.get(f"/sources/{source.id}/approve").status_code == 405  # a link can't approve
