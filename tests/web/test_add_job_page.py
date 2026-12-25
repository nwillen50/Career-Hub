"""Adding a job by link in the web app (CH-247). A mocked HTTP client; no network."""

from __future__ import annotations

import inspect
import re
import threading
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest
from a11y import check_page
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from careerhub import cli
from careerhub.core.migrate import migrate
from careerhub.core.models import Job
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.demo import offline_client
from careerhub.modules.jobs.manual import ManualJobError
from careerhub.web import add_job
from careerhub.web.app import create_app

PORT = 8765
HEADERS = {
    "origin": f"http://127.0.0.1:{PORT}",
    "content-type": "application/x-www-form-urlencoded",
}
LINKEDIN = "https://www.linkedin.com/jobs/view/1"


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


class Web:
    """The app with a job board that answers with `record`; remembers every request made."""

    def __init__(self, session: Session, record: object = None) -> None:
        self.asked: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            self.asked.append(request.url.host)
            return httpx.Response(200, json=record) if record else httpx.Response(404)

        app = create_app(
            "t",
            PORT,
            lambda: True,
            session_factory(session.get_bind()),
            track_client=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        )
        base = f"http://127.0.0.1:{PORT}"
        self.client = TestClient(app, base_url=base, follow_redirects=False)
        self.client.get("/?t=t")

    def add(self, **fields: str) -> httpx.Response:
        found = re.search(r'name="csrf" value="([^"]+)"', self.client.get("/add-job").text)
        assert found
        body = urlencode({"csrf": found.group(1), **fields})
        return self.client.post("/add-job", headers=HEADERS, content=body)


def test_a_greenhouse_link_alone_is_enough(session: Session) -> None:
    record = {"id": 7, "title": "Engineer", "absolute_url": "https://e.example/7", "content": "Hi"}
    web = Web(session, record)
    reply = web.add(url="boards.greenhouse.io/acme/jobs/7")  # pasted without https://
    job = session.query(Job).one()
    assert reply.status_code == 303 and reply.headers["location"] == f"/jobs/{job.id}"
    assert job.title == "Engineer" and web.asked == ["boards-api.greenhouse.io"]


def test_a_linkedin_link_needs_the_rest_and_is_never_requested(session: Session) -> None:
    web = Web(session)
    reply = web.add(url=LINKEDIN, company="Acme <b>", title="Engineer")
    assert reply.status_code == 200 and "description text" in reply.text
    assert 'value="Acme &lt;b&gt;"' in reply.text and LINKEDIN in reply.text  # nothing is lost
    assert check_page(reply.text) == []
    text = "Build things. é " * 2000  # long, and longer still once encoded for the form
    assert web.add(url=LINKEDIN, company="Acme", title="Engineer", text=text).status_code == 303
    job = session.query(Job).one()
    assert (job.url, job.company.name) == (LINKEDIN, "Acme") and "Build things" in str(job.raw_text)
    assert web.asked == []


@pytest.mark.parametrize(
    "fields, message",
    [
        ({"url": ""}, "Paste the job&#39;s link first"),
        ({"url": "https://[abc"}, "not a web address"),
        ({"url": "https://e.example/" + "x" * 2000}, "too long"),
        ({"url": "https://boards.greenhouse.io/acme/jobs/7"}, "HTTP 404"),
    ],
)
def test_a_problem_is_explained_and_adds_nothing(
    session: Session, fields: dict[str, str], message: str
) -> None:
    reply = Web(session).add(**fields)
    assert reply.status_code == 200 and message in reply.text and 'role="alert"' in reply.text
    assert session.query(Job).count() == 0


def test_a_board_that_gives_no_title_is_explained(session: Session) -> None:
    record = {"id": 7, "title": None, "absolute_url": "https://e.example/7"}
    reply = Web(session, record).add(url="https://boards.greenhouse.io/acme/jobs/7")
    assert reply.status_code == 200 and "gave no title" in reply.text


def test_the_page_is_linked_accessible_and_protected(session: Session) -> None:
    web = Web(session)
    assert 'href="/add-job"' in web.client.get("/browse").text
    assert check_page(web.client.get("/add-job").text) == []
    refused = web.client.post("/add-job", headers=HEADERS, content="csrf=wrong&url=x")
    assert refused.status_code == 403


def test_a_slow_job_board_does_not_block_other_pages(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = Web(session)
    threads: list[int] = []

    def slow(*_: object) -> int:
        threads.append(threading.get_ident())
        raise ManualJobError("nothing found")

    loops: list[int] = []
    real = add_job.AddJobForm.read

    def read(body: bytes) -> add_job.AddJobForm:
        loops.append(threading.get_ident())  # the form is read on the server's event loop
        return real(body)

    monkeypatch.setattr(add_job, "add_from_form", slow)
    monkeypatch.setattr(add_job.AddJobForm, "read", read)
    assert "nothing found" in web.add(url="https://e.example").text
    assert threads and loops and threads[0] != loops[0]


def test_the_demo_never_uses_the_network() -> None:
    """The demo's Follow button used the real network, though the demo says it doesn't."""
    with pytest.raises(httpx.ConnectError):
        offline_client().get("https://boards-api.greenhouse.io")
    assert "track_client=offline_client" in inspect.getsource(cli._demo)


def test_a_repeat_says_the_job_was_already_there(session: Session) -> None:
    web = Web(session)
    fields = {"company": "Acme", "title": "Engineer", "text": "Build robots"}
    assert "listed" not in web.add(url=LINKEDIN, **fields).headers["location"]
    again = web.add(url="https://other.example/9", **fields)
    page = web.client.get(again.headers["location"]).text
    assert "already in your list, so nothing was added" in page and check_page(page) == []
    assert session.query(Job).count() == 1
    assert "not a web address" in web.add(url="not a link", **fields).text
