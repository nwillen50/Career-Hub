"""What keeps Career Hub running, and says so when it doesn't (CH-356). Made-up data."""

from __future__ import annotations

import plistlib
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlcipher3
import test_pipeline

from careerhub import cli, pipeline
from careerhub.core import storage
from careerhub.core.migrate import migrate
from careerhub.core.models import utcnow
from careerhub.core.runlog import finish_run, start_run
from careerhub.core.secrets import DATABASE_KEY_NAME, InMemoryKeyStore, KeyStoreUnavailableError
from careerhub.core.storage import WrongKeyError, open_database, session_factory
from careerhub.modules.attention import attention_state
from careerhub.modules.notify import FakeNotifier
from careerhub.schedule import render_plist

env = test_pipeline.env


def test_a_full_disk_is_not_called_a_wrong_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite can't make its -shm file on a full disk (seen on a full 2 MB tmpfs)."""
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    store = InMemoryKeyStore()
    open_database(store).dispose()

    class Full(storage._Connection):
        def execute(self, sql: str, *args: Any) -> Any:
            if "sqlite_master" in sql:
                raise sqlcipher3.OperationalError("database or disk is full")
            return super().execute(sql, *args)

    monkeypatch.setattr(storage, "_Connection", Full)
    with pytest.raises(Exception) as caught:  # noqa: B017, PT011
        open_database(store)
    assert not isinstance(caught.value, WrongKeyError), caught.value


def test_a_night_the_locked_keychain_stopped_is_told_in_the_morning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))

    class Lockable(InMemoryKeyStore):
        locked = False

        def get(self, name: str) -> str | None:
            if self.locked:
                raise KeyStoreUnavailableError("locked")
            return super().get(name)

    store = Lockable()
    engine = open_database(store)
    migrate(engine)
    with session_factory(engine)() as session:  # the night before went well
        run = start_run(session, "nightly")
        run.started_at = utcnow() - timedelta(hours=30)
        finish_run(session, run)
    store.locked = True
    assert cli.main(["nightly", "--if-plugged-in"], store) == 1  # 02:00
    store.locked = False  # the user signs in
    banner = FakeNotifier()
    monkeypatch.setattr(cli, "MacNotifier", lambda: banner)
    cli._notify(store, wait=True, sleep=lambda seconds: None)  # 08:15
    assert banner.sent, "last night's run never started, and nothing says so"


def test_a_backup_that_fails_reaches_the_user(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def full(*args: Any, **kwargs: Any) -> None:
        raise sqlcipher3.OperationalError("database or disk is full")

    monkeypatch.setattr(pipeline, "backup_database", full)
    client = test_pipeline.handler()
    report = pipeline.run_nightly(
        env[0], InMemoryKeyStore(), test_pipeline.SETTINGS, client, test_pipeline.NOW
    )
    assert "backup failed: OperationalError" in report.problems
    with session_factory(env[0])() as session:
        state = attention_state(session)
    assert state.error or "backup" in state.description, state


def test_scheduled_jobs_use_the_data_folder_the_user_chose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen = tmp_path / "My data"
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(chosen))
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cli.main(["schedule", "install"], InMemoryKeyStore()) == 0
    path = tmp_path / "Library" / "LaunchAgents" / "com.careerhub.nightly.plist"
    job = plistlib.loads(path.read_bytes())
    assert str(chosen) in job["StandardOutPath"]
    assert job.get("EnvironmentVariables", {}).get("CAREERHUB_DATA_DIR") == str(chosen)


def test_two_first_commands_at_once_keep_the_key_that_opens_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second one looks before the first has saved its key, and saves its own after."""
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    looked, first_done = threading.Event(), threading.Event()

    class Shared(InMemoryKeyStore):
        def set(self, name: str, value: str) -> None:
            if threading.current_thread().name == "second":
                looked.set()
                first_done.wait(3)
            super().set(name, value)

    store = Shared()

    def second() -> None:
        try:
            open_database(store).dispose()
        except storage.StorageError:
            pass

    thread = threading.Thread(target=second, name="second")
    thread.start()
    assert looked.wait(5)

    def first() -> None:
        engine = open_database(store)
        migrate(engine)
        engine.dispose()
        first_done.set()

    other = threading.Thread(target=first, name="first")
    other.start()
    other.join(20)
    thread.join(20)
    open_database(store).dispose()  # the next start: the Keychain's key must open the file


def test_a_wrong_key_is_still_called_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    store = InMemoryKeyStore()
    open_database(store).dispose()
    store.set(DATABASE_KEY_NAME, "b" * 64)
    with pytest.raises(WrongKeyError):
        open_database(store)


def test_a_good_night_gives_no_warning_in_the_morning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    store = InMemoryKeyStore()
    engine = open_database(store)
    migrate(engine)
    with session_factory(engine)() as session:
        finish_run(session, start_run(session, "nightly"))
    banner = FakeNotifier()
    monkeypatch.setattr(cli, "MacNotifier", lambda: banner)
    cli._notify(store, wait=True, sleep=lambda seconds: None)
    assert not banner.sent


def test_jobs_get_no_variable_when_the_usual_folder_is_used(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("CAREERHUB_DATA_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    for command in ("nightly", "menubar"):
        assert "EnvironmentVariables" not in plistlib.loads(render_plist("02:00", command=command))
