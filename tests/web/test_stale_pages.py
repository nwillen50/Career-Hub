"""Pages left open, double clicks, and slow answers must not lose or repeat anything (CH-287)."""

from __future__ import annotations

import asyncio
import html
import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx
import test_plan_tab
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from test_plan_tab import web
from test_reactions import post
from test_today import add_job

from careerhub.core.migrate import migrate
from careerhub.core.models import Application, Interaction, Job, Person, PlanBlock
from careerhub.core.paths import data_dir
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import LLMRequest, LLMResponse, Router
from careerhub.llm.cache import ResponseCache
from careerhub.llm.fake import FakeProvider
from careerhub.modules.jobs.applications import track
from careerhub.modules.jobs.manual import manual_source
from careerhub.web.app import create_app

session = test_plan_tab.session  # the fixture
BASE = "http://127.0.0.1:8765"


def shown_form(page: str, form_id: str) -> dict[str, str]:
    """Return what a browser would post for the form with this id: hidden, text and selected."""
    inside = page.split(f'id="{form_id}"', 1)[1].split("</form>", 1)[0]
    tags = re.findall(r"<input[^>]*>", inside)
    tags += [t for t in re.findall(r"<input[^>]*>", page) if f'form="{form_id}"' in t]
    fields = {}
    for tag in tags:
        name = re.search(r' name="([^"]*)"', tag)
        value = re.search(r' value="([^"]*)"', tag)
        if name and value and name[1] != "csrf":
            fields[name[1]] = html.unescape(value[1])
    for select_ in re.findall(rf'<select name="(\w+)" form="{form_id}".*?</select>', page, re.S):
        chosen = re.search(r'value="(\w+)" selected', page.split(f'form="{form_id}"', 1)[1])
        assert chosen
        fields[select_] = chosen[1]
    return fields


def save_row(client: TestClient, path: str, fields: dict[str, str]) -> httpx.Response:
    return post(client, path, urlencode(fields), htmx=path.startswith("/app"))


def fill_in_a_name() -> None:
    """Write a profile: no question is sent while the user's name is unknown (CH-324)."""
    path = data_dir() / "profile" / "profile.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\nname: Jane Sample\n---\n", encoding="utf-8")


def test_an_old_tracker_tab_saves_only_what_was_edited(session: Session) -> None:
    job = add_job(session, 1, 90)
    row_id = track(session, job.id, "interested").id
    client = web(session)
    old_tab = shown_form(client.get("/tracker").text, f"row-{row_id}")
    assert old_tab["status"] == old_tab["was_status"] == "interested"
    post(client, f"/jobs/{job.id}/react", "reaction=applied", htmx=True)  # in another tab
    reply = save_row(client, f"/applications/{row_id}", {**old_tab, "next_step": "email Dana"})
    session.expire_all()
    row = session.get_one(Application, row_id)
    assert (row.status, row.next_step) == ("applied", "email Dana")
    assert 'value="applied" selected' in reply.text  # the row now shows what is saved


def test_an_edited_status_is_saved_and_a_refused_one_can_be_saved_again(session: Session) -> None:
    row_id = track(session, add_job(session, 1, 90).id, "interested").id
    client = web(session)
    fields = shown_form(client.get("/tracker").text, f"row-{row_id}")
    refused = save_row(
        client, f"/applications/{row_id}", {**fields, "status": "applied", "follow_up": "soon"}
    )
    again = shown_form(refused.text, f"row-{row_id}")
    assert (again["status"], again["was_status"]) == ("applied", "interested")
    save_row(client, f"/applications/{row_id}", {**again, "follow_up": ""})
    session.expire_all()
    assert session.get_one(Application, row_id).status == "applied"


def test_an_old_contacts_tab_does_not_erase_an_email(session: Session) -> None:
    job = add_job(session, 1, 90)
    person = Person(full_name="Dana Lee", company_id=job.company_id, how_known='old "team" mate')
    session.add(person)
    session.commit()
    client = web(session)
    old_tab = shown_form(client.get("/contacts").text, f"how-{person.id}")
    save_row(client, f"/people/{person.id}", {**old_tab, "email": "dana@example.com"})
    save_row(client, f"/people/{person.id}", {**old_tab, "how_known": "met at a fair"})
    session.expire_all()
    saved = session.get_one(Person, person.id)
    assert (saved.email, saved.how_known) == ("dana@example.com", "met at a fair")
    now = shown_form(client.get("/contacts").text, f"how-{person.id}")
    save_row(client, f"/people/{person.id}", {**now, "email": ""})  # clearing one still works
    session.expire_all()
    assert session.get_one(Person, person.id).email is None


def test_a_double_click_logs_one_contact_and_a_different_one_still_counts(session: Session) -> None:
    person = Person(full_name="Dana Lee")
    session.add(person)
    session.commit()
    client = web(session)
    body = f"person={person.id}&channel=email&summary=hi&follow_up=2026-12-30"
    for text in (body, body, body.replace("=hi", "=hello")):
        assert post(client, "/interactions", text).status_code == 303
    assert session.scalar(select(func.count()).select_from(Interaction)) == 2


def test_done_on_a_replaced_plan_says_it_was_not_saved(session: Session) -> None:
    add_job(session, 1, 90)
    client = web(session)
    post(client, "/plan/keep", "")
    found = re.search(r"/plan/blocks/\d+/done", client.get("/plan").text)
    assert found
    post(client, "/plan/new", "")  # in another tab
    reply = post(client, found.group(), "")
    assert "Not saved: that plan was replaced" in client.get(reply.headers["location"]).text
    assert "Not saved" not in client.get("/plan").text
    done = select(func.count()).select_from(PlanBlock).where(PlanBlock.done_at.is_not(None))
    assert session.scalar(done) == 0


class SlowModel(FakeProvider):
    """A model that takes a while to answer."""

    def complete(self, request: LLMRequest) -> LLMResponse:
        time.sleep(1.5)
        return super().complete(request)


class HeldModel(FakeProvider):
    """A model that answers only when the test lets it, so no clock is involved."""

    def __init__(self) -> None:
        super().__init__("m", replies=[json.dumps({"answer": "ok"})])
        self.asked, self.may_answer = threading.Event(), threading.Event()
        self.answered = False

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.asked.set()
        self.may_answer.wait(10)
        self.answered = True
        return super().complete(request)


async def signed_in(client: httpx.AsyncClient, page: str) -> str:
    """Start the session and return the page's CSRF token."""
    await client.get("/?t=t")
    found = re.search(r'name="csrf" value="([^"]+)"', (await client.get(page)).text)
    assert found
    return found[1]


def test_other_pages_answer_while_a_question_waits(tmp_path: Path) -> None:
    fill_in_a_name()
    engine = open_engine(tmp_path / "web.db", new_database_key(), one_connection_per_use=True)
    migrate(engine)
    model = HeldModel()
    app = create_app(
        "t",
        8765,
        lambda: True,
        session_factory(engine),
        open_router=lambda: (Router([model]), ["m"]),
    )

    async def ask_and_look() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            form = {"csrf": await signed_in(client, "/conversation"), "question": "why?"}
            asked = asyncio.create_task(
                client.post("/conversation", data=form, headers={"origin": BASE})
            )
            assert await asyncio.to_thread(model.asked.wait, 10)
            assert (await client.get("/plan")).status_code == 200
            assert not model.answered  # the page came while the question still waited
            model.may_answer.set()
            assert (await asked).status_code == 303

    asyncio.run(ask_and_look())


def test_a_double_click_adds_one_job(tmp_path: Path) -> None:
    engine = open_engine(tmp_path / "web.db", new_database_key(), one_connection_per_use=True)
    migrate(engine)
    session = session_factory(engine)()
    manual_source(session)
    url = "https://boards.greenhouse.io/acme/jobs/7"
    both = threading.Barrier(2, timeout=0.5)

    def board(request: httpx.Request) -> httpx.Response:
        try:
            both.wait()  # hold the first request until the second is here, if it ever comes
        except threading.BrokenBarrierError:
            pass
        posting = {"id": 7, "title": "Engineer", "absolute_url": url, "content": "Hi"}
        return httpx.Response(200, json=posting)

    app = create_app(
        "t",
        8765,
        lambda: True,
        session_factory(engine),
        track_client=lambda: httpx.Client(transport=httpx.MockTransport(board)),
    )

    async def press_twice() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            form = {"csrf": await signed_in(client, "/add-job"), "url": url, "company": "Acme"}
            replies = await asyncio.gather(
                *(client.post("/add-job", data=form, headers={"origin": BASE}) for _ in range(2))
            )
            return [reply.status_code for reply in replies]

    assert asyncio.run(press_twice()) == [303, 303]
    assert session.scalar(select(func.count()).select_from(Job)) == 1


def test_a_double_click_on_ask_pays_once(tmp_path: Path) -> None:
    fill_in_a_name()
    engine = open_engine(tmp_path / "web.db", new_database_key(), one_connection_per_use=True)
    migrate(engine)
    model = SlowModel("m", replies=[json.dumps({"answer": "ok"})] * 2)
    router = Router([model], cache=ResponseCache(session_factory(engine)))
    app = create_app(
        "t", 8765, lambda: True, session_factory(engine), open_router=lambda: (router, ["m"])
    )

    async def press_twice() -> list[int]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            form = {"csrf": await signed_in(client, "/conversation"), "question": "why?"}
            replies = await asyncio.gather(
                *(
                    client.post("/conversation", data=form, headers={"origin": BASE})
                    for _ in range(2)
                )
            )
            return [reply.status_code for reply in replies]

    assert asyncio.run(press_twice()) == [303, 303]
    assert len(model.requests) == 1
