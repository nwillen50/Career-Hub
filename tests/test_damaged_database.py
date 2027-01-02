"""A damaged page, a full disk, emptied files and closed windows are told (CH-378). Made-up data."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from careerhub import cli
from careerhub.cli import main
from careerhub.core import storage
from careerhub.core.backup import list_backups
from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Job, Person, RunLog
from careerhub.core.runlog import CUT_OFF, why_it_failed
from careerhub.core.storage import open_database, session_factory
from careerhub.demo import FileKeyStore
from careerhub.modules.attention import attention_state
from careerhub.modules.jobs import approve_source, propose_source
from careerhub.pipeline import run_nightly
from careerhub.web.app import create_app, make_session_opener

NOON = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
JOB = {"location": {"name": "Boston, MA"}, "content": "Build ML systems. " * 50}
BOARD = {
    "jobs": [
        {"id": n, "title": t, "absolute_url": f"https://example.com/{n}", **JOB}
        for n, t in enumerate(["ML Engineer", "Senior Sales Director"])
    ]
}
SETTINGS = {
    "providers": [{"name": "local1", "kind": "local", "model": "m"}],
    "model_routes": {"extract": ["local1"], "score": ["local1"]},
}


def answer(request: httpx.Request) -> httpx.Response:
    if request.url.host == "boards-api.greenhouse.io":
        return httpx.Response(200, json=BOARD)
    prompt = json.loads(request.content)["messages"][-1]["content"]
    text = (
        {"level": "new_grad"}
        if "extract structured facts" in prompt
        else {"criteria": [{"name": "field", "score": 8, "reason": "r"}], "explanation": "ok"}
    )
    message = {"message": {"content": json.dumps(text)}}
    usage = {"prompt_tokens": 1, "completion_tokens": 1}
    return httpx.Response(200, json={"choices": [message], "usage": usage})


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    data = tmp_path / "data"
    (data / "profile").mkdir(parents=True)
    (tmp_path / "keys").mkdir()
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(data))
    (data / "settings.json").write_text(json.dumps(SETTINGS))
    profile = data / "profile"
    (profile / "profile.md").write_text("---\nname: Jane Sample\nskills: [Python]\n---\n")
    (profile / "preferences.yaml").write_text(
        "hard_constraints:\n  excluded_title_words: [senior]\n"
    )
    (profile / "rubric.yaml").write_text(
        "version: 1\ncriteria:\n  - {name: field, weight: 1, description: d}\n"
    )
    (profile / "ready.json").write_text('{"since": "2026-10-01"}')
    keys = FileKeyStore(tmp_path / "keys")
    engine = open_database(keys)
    migrate(engine)
    with session_factory(engine)() as session:
        source = propose_source(
            session, "greenhouse", "Acme", "https://boards.greenhouse.io/acme", {"board": "acme"}
        )
        approve_source(session, source.id)
        session.add(Person(full_name="Ada Sample"))
        session.commit()
    engine.dispose()
    monkeypatch.setattr(
        cli,
        "run_nightly",
        lambda e, s: run_nightly(e, s, client=httpx.Client(transport=httpx.MockTransport(answer))),
    )
    return keys


def damage(store: FileKeyStore, data: Path, table: str) -> None:
    """Overwrite one page (4 KB), as a bad disk block or a broken sync does."""
    engine = open_database(store)
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
        query = f"SELECT rootpage FROM sqlite_master WHERE name = '{table}'"
        page = int(connection.exec_driver_sql(query).scalar_one())
    engine.dispose()
    with (data / "careerhub.db").open("r+b") as handle:
        handle.seek((page - 1) * 4096)
        handle.write(b"\x5a" * 4096)


@pytest.mark.parametrize("command", [["nightly"], ["attention"], ["attention", "--notify"]])
def test_a_damaged_database_is_told_with_what_to_do(
    store: FileKeyStore, tmp_path: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    assert main(["nightly"], store) == 0
    damage(store, tmp_path / "data", "job")
    capsys.readouterr()
    main(command, store)  # must not end in a traceback
    if command != ["attention", "--notify"]:
        assert "backup" in "".join(capsys.readouterr())


def test_a_backup_that_fails_every_night_is_told(store: FileKeyStore, tmp_path: Path) -> None:
    """The night is saved as a success with no problems, and no backup is made from then on."""
    assert main(["nightly"], store) == 0
    damage(store, tmp_path / "data", "conversation_message")
    before = list_backups()
    for _ in range(2):
        try:
            main(["nightly"], store)
        except BaseException as error:
            print("nightly ended in", type(error).__name__)
    assert list_backups() == before  # right: a damaged copy never pushes out a good one
    with session_factory(open_database(store))() as session:
        run = session.scalars(select(RunLog).order_by(RunLog.id.desc())).first()
        assert run is not None
        state = attention_state(session)
        assert state.backup_failed, (run.status, run.problems, state.description)


def test_the_reason_shown_for_a_damaged_database_is_not_that_the_mac_slept(
    store: FileKeyStore, tmp_path: Path
) -> None:
    assert main(["nightly"], store) == 0
    damage(store, tmp_path / "data", "job")
    try:
        main(["nightly"], store)
    except BaseException as error:
        print("nightly ended in", type(error).__name__)
    engine = open_database(store)
    with session_factory(engine)() as session:
        run = session.scalars(select(RunLog).order_by(RunLog.id.desc())).first()
        assert run is not None
        reason = why_it_failed(run)
    assert reason != CUT_OFF  # "the Mac was off or asleep, or it was stopped"


def test_the_web_app_says_what_to_do_for_a_damaged_database(
    store: FileKeyStore, tmp_path: Path
) -> None:
    assert main(["nightly"], store) == 0
    damage(store, tmp_path / "data", "job")
    app = create_app("t", 8000, lambda: True, make_session_opener(store), store, lambda: False)
    page = TestClient(app, base_url="http://127.0.0.1:8000", raise_server_exceptions=False)
    page.get("/?t=t")
    reply = page.get("/browse")
    print(reply.status_code, reply.text[:80])
    assert "backup" in reply.text


def test_a_disk_that_fills_up_during_a_night_is_told(
    store: FileKeyStore, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    prepare = storage.sqlcipher3.connect

    def small(*args: Any, **kwargs: Any) -> Any:
        connection = prepare(*args, **kwargs)
        plain = connection.execute

        def execute(sql: str, *more: Any) -> Any:
            found = plain(sql, *more)
            if sql.startswith("PRAGMA busy_timeout"):  # no page can be added: SQLITE_FULL
                plain("PRAGMA max_page_count = 1")
            return found

        connection.execute = execute
        return connection

    monkeypatch.setattr(storage.sqlcipher3, "connect", small)
    monkeypatch.setitem(BOARD["jobs"][0], "content", "Much text. " * 9000)  # type: ignore[index]
    assert main(["nightly"], store) == 1
    with session_factory(open_database(store))() as session:
        run = session.scalars(select(RunLog)).one()
        reason = why_it_failed(run)
    said = "".join(capsys.readouterr())
    assert "offline" not in str(reason) and "full" in said, (reason, said)


def test_an_emptied_preferences_file_is_told(
    store: FileKeyStore, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "data/profile/preferences.yaml").write_bytes(b"")
    main(["nightly"], store)
    said = "".join(capsys.readouterr())
    with session_factory(open_database(store))() as session:
        senior = session.scalars(
            select(Assessment).join(Job).where(Job.title.like("Senior%"))
        ).first()
        assert senior is None or not senior.filter_passed or "preferences.yaml" in said, said


DEMO = """
import sys
from pathlib import Path
import careerhub.demo as demo
def wait(*a):
    print("building", flush=True)
    import time; time.sleep(30)
demo._seed_jobs = wait
demo.build_demo(Path(sys.argv[1]))
"""


def test_a_demo_whose_window_was_closed_can_be_started_again(tmp_path: Path) -> None:
    from careerhub.demo import reset_folder

    folder = tmp_path / "careerhubDemo"
    process = subprocess.Popen(
        [sys.executable, "-c", DEMO, str(folder)], stdout=subprocess.PIPE, text=True
    )
    assert process.stdout is not None and process.stdout.readline() == "building\n"
    process.send_signal(signal.SIGHUP)  # the Terminal window is closed
    process.wait(timeout=10)
    assert os.path.exists(folder)
    reset_folder(folder)  # `hub demo --reset`


def test_a_newer_database_is_told(store: FileKeyStore, capsys: pytest.CaptureFixture[str]) -> None:
    engine = open_database(store)
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE alembic_version SET version_num = 'feedfacecafe'")
    engine.dispose()
    assert main(["sources", "list"], store) == 1
    assert "newer" in "".join(capsys.readouterr())
