"""One run at a time, and a morning notification that is about it (CH-274)."""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, select
from test_pipeline import SETTINGS, env, handler  # noqa: F401  (env is a fixture)

from careerhub import cli
from careerhub.cli import main
from careerhub.core.migrate import migrate
from careerhub.core.models import RunLog, utcnow
from careerhub.core.runlock import RunInProgress, only_run, run_is_alive, running_step
from careerhub.core.runlog import start_run
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.storage import open_database, session_factory
from careerhub.modules.attention import AttentionState, attention_state
from careerhub.modules.notify import BROKEN_FILE, FINISH_TRIES, START_TRIES, wait_for_run
from careerhub.pipeline import NightlyReport, run_nightly, run_refresh


@pytest.fixture
def banners(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Collect what the Mac would show."""
    shown: list[str] = []
    monkeypatch.setattr(
        "careerhub.modules.notify.MacNotifier.send", lambda self, n: shown.append(n.body)
    )
    return shown


def test_a_second_run_does_nothing_while_one_is_working(env: tuple[Engine, Path]) -> None:  # noqa: F811
    engine, _ = env
    reads: list[int] = []
    started, go, inner = threading.Event(), threading.Event(), handler()

    def slow(request: httpx.Request) -> httpx.Response:
        reply = inner._transport.handle_request(request)
        if "boards" not in request.url.host and "extract structured" in request.content.decode():
            reads.append(1)
            started.set()
            assert go.wait(20)
        return reply

    client = httpx.Client(transport=httpx.MockTransport(slow))
    first = threading.Thread(
        target=run_nightly, args=(engine, InMemoryKeyStore(), SETTINGS, client)
    )
    first.start()
    try:
        assert started.wait(20) and run_is_alive()
        for run in (run_nightly, run_refresh):
            with pytest.raises(RunInProgress):
                run(engine, InMemoryKeyStore(), SETTINGS, client)
        with session_factory(engine)() as session:
            assert [r.status for r in session.scalars(select(RunLog))] == ["running"]
    finally:
        go.set()
        first.join()
    assert len(reads) == 1 and not run_is_alive()
    with session_factory(engine)() as session:
        assert [r.status for r in session.scalars(select(RunLog))] == ["succeeded"]


@pytest.mark.parametrize("command", [["nightly"], ["nightly", "--if-plugged-in"], ["refresh"]])
def test_the_commands_say_a_run_is_in_progress(
    command: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    with only_run():
        assert main(command, InMemoryKeyStore()) == 0
    assert "already in progress" in capsys.readouterr().out


def test_looking_never_stops_a_run_from_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    stop = threading.Event()

    def look() -> None:
        while not stop.is_set():
            run_is_alive()

    lookers = [threading.Thread(target=look) for _ in range(2)]
    for thread in lookers:
        thread.start()
    try:
        for _ in range(20):
            with only_run():
                pass
            time.sleep(0.001)
    finally:
        stop.set()
        for thread in lookers:
            thread.join()


def test_a_killed_run_lets_go_of_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    code = (
        "import time; from careerhub.core.runlock import only_run\n"
        "with only_run():\n    print('held', flush=True); time.sleep(60)"
    )
    with subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True) as run:
        assert run.stdout is not None and run.stdout.readline() == "held\n"
        assert run_is_alive()
        run.kill()
        run.wait()
    assert not run_is_alive()


def test_a_run_that_slept_is_not_called_failed(env: tuple[Engine, Path]) -> None:  # noqa: F811
    engine, _ = env
    with session_factory(engine)() as session:
        for hours in (30, 7):  # an older one that was cut off, and the one working now
            run = start_run(session, "nightly")
            run.started_at = utcnow() - timedelta(hours=hours)
        session.commit()
        with only_run():
            state = attention_state(session)
            assert state.error  # the newest run that is over was cut off
            session.delete(session.get(RunLog, 1))
            session.commit()
            assert not attention_state(session).error
        assert attention_state(session).error  # now nothing holds the lock


def test_the_notification_waits_for_the_run_that_starts_with_it() -> None:
    steps: list[float] = []
    # Not there yet, starting, working twice, done.
    alive = iter([False, False, True, True, True, False])
    assert wait_for_run(lambda: False, lambda: next(alive), steps.append)
    assert steps == [15.0, 15.0, 30.0, 30.0]
    assert wait_for_run(lambda: True, lambda: False, steps.append) and len(steps) == 4
    steps.clear()
    assert wait_for_run(lambda: False, lambda: False, steps.append)  # no run tonight
    assert len(steps) == START_TRIES
    steps.clear()
    assert not wait_for_run(lambda: True, lambda: True, steps.append)
    assert len(steps) == FINISH_TRIES


def test_the_notification_is_about_tonights_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, banners: list[str]
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    store = InMemoryKeyStore()
    engine = open_database(store)
    migrate(engine)
    with session_factory(engine)() as session:
        old = start_run(session, "nightly")
        old.status, old.started_at = "failed", utcnow() - timedelta(days=2)
        session.commit()
    with only_run():  # a run that outlasts even the wait
        assert cli._notify(store, sleep=lambda seconds: None) == 0
    assert banners == []  # and today's one is not used up

    def tonights_run(seconds: float) -> None:
        with session_factory(engine)() as session:
            session.add(RunLog(step="nightly", status="failed", started_at=utcnow()))
            session.commit()

    assert cli._notify(store, wait=True, sleep=tonights_run) == 0
    assert banners == ["The nightly run failed. Open Today to see what happened."]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("settings.json", '{"nightly_run_tme": "02:00"}'),
        ("profile/preferences.yaml", "hard_constraints: [oops"),
    ],
)
def test_a_mistake_in_a_file_is_announced_once(
    name: str, text: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, banners: list[str]
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "profile").mkdir()
    (tmp_path / name).write_text(text, encoding="utf-8")
    store = InMemoryKeyStore()
    for _ in range(2):
        assert cli._notify(store, wait=True, sleep=lambda seconds: None) == 0
    assert banners == [BROKEN_FILE.body]


def test_a_missed_night_waits_for_the_refresh_that_started_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the Mac wakes after lunch, macOS starts both; giving way would lose the night."""
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    refresh = only_run("refresh")
    refresh.__enter__()
    pauses: list[float] = []

    def finish(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 2:
            refresh.__exit__(None, None, None)

    with only_run("nightly", sleep=finish):
        assert running_step() == "nightly" and len(pauses) == 2
        with pytest.raises(RunInProgress), only_run("refresh"):
            pass
    assert running_step() is None


def test_the_nightly_command_does_not_give_way_to_a_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    ran: list[str] = []

    def night(engine: object, store: object) -> NightlyReport:
        ran.append("nightly")
        return NightlyReport()

    monkeypatch.setattr(cli, "run_nightly", night)
    with only_run("refresh"):
        assert main(["nightly"], InMemoryKeyStore()) == 0
        assert main(["refresh"], InMemoryKeyStore()) == 0
    assert ran == ["nightly"] and "already in progress" in capsys.readouterr().out


def test_a_job_without_wait_still_shows_todays_notification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, banners: list[str]
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "attention_state", lambda session: AttentionState(2, 3, False))
    run = only_run()
    run.__enter__()
    assert cli._notify(InMemoryKeyStore(), sleep=lambda s: run.__exit__(None, None, None)) == 0
    assert banners == ["3 top jobs to look at and 2 follow-ups due. Open Today."]


def test_the_web_app_opens_to_explain_a_broken_settings_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "settings.json").write_text('{"nightly_run_time": "2am"}', encoding="utf-8")
    served: list[int] = []

    def serve(port: int, build: Any) -> int:
        served.append(port)
        web = TestClient(build("t"), base_url=f"http://127.0.0.1:{port}")
        assert "settings" in web.get("/?t=t").text.lower()
        return 0

    monkeypatch.setattr(cli, "_serve", serve)
    store = InMemoryKeyStore()
    monkeypatch.setattr(cli, "KeychainKeyStore", lambda: store)
    monkeypatch.setattr("careerhub.web.app.KeychainKeyStore", lambda: store)
    with socket.socket() as free:  # a fixed port may be taken by another program
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    assert main(["web", "--port", str(port)], InMemoryKeyStore()) == 0
    assert served == [port]
