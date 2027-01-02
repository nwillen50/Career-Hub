"""Two things at once, and linked files, from the Dec 29 night review (CH-333)."""

from __future__ import annotations

import re
import shutil
import threading
import time
from collections import Counter
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

import careerhub.core.storage as storage
from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Person, Source, utcnow
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import LLMRequest, LLMResponse, Router
from careerhub.llm.cache import ResponseCache
from careerhub.llm.provider import Destination
from careerhub.modules.jobs.ingest import STREAK_KEY, NormalizedJob, ingest_source
from careerhub.modules.proposals import PreferenceChange, RubricChange, accept, propose
from careerhub.modules.rubric_effect import labels_path
from careerhub.modules.rubric_proposals import propose_rubric_change
from careerhub.profile.files import preferences_path
from careerhub.profile.rubric import rubric_path
from careerhub.web.app import create_app

PORT = 8765


@pytest.fixture
def sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sessionmaker[Session]:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data" / "profile").mkdir(parents=True)
    engine = open_engine(tmp_path / "t.db", new_database_key(), one_connection_per_use=True)
    migrate(engine)
    return session_factory(engine)


class Model:
    """Answers like a model that takes a moment, and counts each prompt."""

    name = model = "m"
    trains_on_data = False
    destination = Destination.LOCAL

    def __init__(self) -> None:
        self.asked: Counter[str] = Counter()

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.asked[request.prompt] += 1
        time.sleep(0.1)
        if "extract structured facts" in request.prompt:
            text = '{"level": "unknown"}'
        else:
            names = ["field", "title fit"] if "title fit" in request.prompt.lower() else ["field"]
            rows = ",".join(f'{{"name": "{n}", "score": 5, "reason": "r"}}' for n in names)
            text = f'{{"criteria": [{rows}], "explanation": "ok"}}'
        return LLMResponse(text=text, provider="m", model="m")


def test_check_the_effect_pressed_twice_asks_the_model_once(
    sessions: sessionmaker[Session],
) -> None:
    """README: "An action pressed twice must do its work once"; this one costs money."""
    rubric_path().write_text(
        "version: 1\ncriteria:\n  - {name: field, weight: 1, description: Right.}\n"
    )
    (rubric_path().parent / "profile.md").write_text("---\nname: Jane Sample\n---\n")
    labels_path().parent.mkdir(parents=True)
    shutil.copy(Path(__file__).parents[1] / "evals/ranking/sample.yaml", labels_path())
    with sessions() as session:
        change = RubricChange(action="add", name="title fit", weight=3, description="Fits.")
        number = propose_rubric_change(session, change).id
        accept(session, number)
    model = Model()
    router = Router([model], cache=ResponseCache(sessions))
    app = create_app("t", PORT, lambda: True, sessions, open_eval=lambda: (router, ["m"], ["m"]))
    with TestClient(app, base_url=f"http://127.0.0.1:{PORT}") as client:
        page = client.get("/?t=t").text
        csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
        path, answers = f"/proposals/{number}/effect", []

        def press() -> None:
            answers.append(client.post(path, data={"csrf": csrf}).status_code)

        clicks = [threading.Thread(target=press) for _ in range(2)]
        for click in clicks:
            click.start()
            time.sleep(0.03)
        for click in clicks:
            click.join()
    assert answers == [200, 200]
    assert max(model.asked.values()) == 1


def test_a_slow_job_board_does_not_keep_the_database_locked(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The nightly run waits for a board while it holds the write lock; the web app can't save."""
    monkeypatch.setattr(storage, "BUSY_TIMEOUT_MS", 200)
    with sessions() as session:
        company = Company(name="Acme", name_key="acme")
        person = Person(full_name="Ann Sample")
        source = Source(
            kind="lever", name="Acme", url="https://x.example", status="approved",
            config={"board": "acme", STREAK_KEY: "1"},
        )  # fmt: skip
        session.add_all([company, person, source])
        session.flush()
        for n in range(20):
            session.add(
                Job(company=company, source_id=source.id, external_id=str(n), title=f"T{n}",
                    url=f"https://x.example/{n}", dedupe_key=str(n), first_seen_at=utcnow(),
                    last_seen_at=utcnow())
            )  # fmt: skip
        session.commit()
        saved: list[str] = []

        def board_answers_slowly(*_: object) -> bool:
            """Stand in for the request; the user saves something in the web app meanwhile."""
            with sessions() as web:
                web.get(Person, person.id).how_known = "met at a fair"
                try:
                    web.commit()
                    saved.append("ok")
                except OperationalError as error:
                    saved.append(str(error.orig))
            return True

        listing = [NormalizedJob("Acme", "1", "T1", "https://x.example/1", None, "text", {})]
        ingest_source(session, source, lambda *_: listing, "Lever", httpx.Client(),
                      check_gone=board_answers_slowly)  # fmt: skip
    assert set(saved) == {"ok"}


def test_accept_keeps_a_linked_preferences_file_linked(
    sessions: sessionmaker[Session], tmp_path: Path
) -> None:
    real = tmp_path / "mine.yaml"
    real.write_text("hard_constraints:\n  excluded_title_words: [sales]\n")
    preferences_path().symlink_to(real)
    with sessions() as session:
        change = PreferenceChange(key="excluded_title_words", action="add", value="intern")
        accept(session, propose(session, change).id)
    assert preferences_path().is_symlink() and "intern" in real.read_text()
