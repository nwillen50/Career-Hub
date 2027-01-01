"""Good nights that looked missed, and the copy before an update (CH-356). Made-up data."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from careerhub import cli
from careerhub.core.migrate import migrate
from careerhub.core.runlog import finish_run, start_run
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.storage import CantOpenError, open_database, open_engine, session_factory
from careerhub.modules.notify import FakeNotifier

KEY = "a" * 64


@pytest.fixture
def new_york(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def morning(
    folder: Path, monkeypatch: pytest.MonkeyPatch, started: datetime | None, now: datetime
) -> list[str]:
    """Show the notification at `now`, after one good run that began at `started`."""
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(folder))
    store = InMemoryKeyStore()
    engine = open_database(store)
    migrate(engine)
    if started is not None:
        with session_factory(engine)() as session:
            run = start_run(session, "nightly")
            finish_run(session, run)
            run.started_at, run.finished_at = started, started + timedelta(hours=1)
            session.commit()
    banner = FakeNotifier()
    monkeypatch.setattr(cli, "MacNotifier", lambda: banner)
    monkeypatch.setattr(cli, "utcnow", lambda: now)
    cli._notify(store, wait=True, sleep=lambda seconds: None)
    return [n.body for n in banner.sent]


def test_a_run_by_hand_that_was_still_working_at_two_is_last_nights_run(
    new_york: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Started by hand 01:30 to 02:30; the 02:00 job found it working and did nothing."""
    started = datetime(2026, 11, 10, 6, 30, tzinfo=UTC)
    now = datetime(2026, 11, 10, 13, 15, tzinfo=UTC)
    assert morning(tmp_path, monkeypatch, started, now) == []


def test_a_new_run_time_in_the_settings_is_no_night_that_never_began(
    new_york: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The setting says 05:00, but the loaded job still runs at 02:00: a false alarm daily."""
    (tmp_path / "settings.json").write_text(json.dumps({"nightly_run_time": "05:00"}))
    started = datetime(2026, 11, 10, 7, 0, tzinfo=UTC)
    now = datetime(2026, 11, 10, 13, 15, tzinfo=UTC)
    assert morning(tmp_path, monkeypatch, started, now) == []


def test_a_flight_west_is_no_night_that_never_began(
    new_york: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ran at 02:00 in New York; opened at 09:30 in Los Angeles the same day."""
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    started = datetime(2026, 11, 10, 7, 0, tzinfo=UTC)
    now = datetime(2026, 11, 10, 17, 30, tzinfo=UTC)
    assert morning(tmp_path, monkeypatch, started, now) == []


def test_the_first_morning_after_installing_is_no_missed_night(
    new_york: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First run by hand at 20:00 (setup step 6), schedule installed at 07:45 (step 7)."""
    started = datetime(2026, 11, 10, 1, 0, tzinfo=UTC)
    now = datetime(2026, 11, 10, 13, 15, tzinfo=UTC)
    assert morning(tmp_path, monkeypatch, started, now) == []


def test_the_documented_copy_before_a_second_update_can_be_opened(tmp_path: Path) -> None:
    """The first copy had a -wal file, the second none: the old -wal stays beside the new copy."""
    setup = (Path(__file__).parents[1] / "docs" / "setup.md").read_text(encoding="utf-8")
    found = re.search(r"```bash\n(cd [^\n]*CareerHub\"\ncopy=.*?)cd -\n", setup, re.S)
    assert found
    data = tmp_path / "Library" / "Application Support" / "CareerHub"
    data.mkdir(parents=True)

    def copy() -> None:
        env = {**os.environ, "HOME": str(tmp_path)}
        subprocess.run(["bash", "-ec", found.group(1)], check=True, env=env)

    def add(first: int, last: int) -> None:
        with engine.begin() as connection:
            for n in range(first, last):
                connection.exec_driver_sql("INSERT INTO note VALUES (?, ?)", (n, "x" * 200))

    engine = open_engine(data / "careerhub.db", KEY)
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE note (n INTEGER, body TEXT)")
    add(0, 100)
    copy()  # update 1: something (a scheduled job) had the database open, so there is a -wal
    add(100, 2000)
    engine.dispose()  # everything closed: SQLite removes the live -wal
    time.sleep(1.1)  # the folder's name has the second in it
    copy()  # update 2
    newest = max(data.glob("before-update-*"))
    copied = open_engine(newest / "careerhub.db", KEY)
    with copied.connect() as connection:
        assert connection.exec_driver_sql("SELECT count(*) FROM note").scalar_one() == 2000
        assert connection.exec_driver_sql("PRAGMA integrity_check").scalars().all() == ["ok"]


def test_a_database_that_may_not_be_read_is_told_in_words(tmp_path: Path) -> None:
    """`unable to open database file` (no permission, a folder) comes from connect() itself."""
    (tmp_path / "careerhub.db").mkdir()
    with pytest.raises(CantOpenError):
        open_engine(tmp_path / "careerhub.db", KEY)
