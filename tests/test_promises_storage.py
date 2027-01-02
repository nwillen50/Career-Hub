"""The database and its backups are never lost or replaced (mutation review). All made up."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from careerhub.core import backup as backup_module
from careerhub.core import storage
from careerhub.core.backup import RestoreError, backup_database, restore_backup
from careerhub.core.migrate import migrate
from careerhub.core.secrets import DATABASE_KEY_NAME, InMemoryKeyStore, new_database_key
from careerhub.core.storage import DataMissingError, open_database, open_engine

KEY = new_database_key()


def make_backup(folder: Path, name: str, *statements: str) -> Path:
    """Make a small encrypted database and return its path."""
    path = folder / name
    engine = open_engine(path, KEY)
    with engine.connect() as connection:
        for statement in statements:
            connection.exec_driver_sql(statement)
        connection.commit()
        connection.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    engine.dispose()
    return path


def test_a_lost_key_is_reported_and_no_new_one_is_made(tmp_path: Path) -> None:
    """A new key could not open the data, and would hide that the old one must be found."""
    path = tmp_path / "careerhub.db"
    open_database(InMemoryKeyStore(), path).dispose()
    empty = InMemoryKeyStore()
    with pytest.raises(DataMissingError, match="has no key"):
        open_database(empty, path)
    assert empty.get(DATABASE_KEY_NAME) is None


def test_a_backup_that_fails_halfway_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else a copy as large as the database stays on a disk that is already full."""

    def full(source: Path, target: Path) -> None:
        raise OSError("disk full")

    engine = open_engine(tmp_path / "t.db", KEY)
    (tmp_path / "backups").mkdir()
    monkeypatch.setattr(backup_module.os, "replace", full)
    with pytest.raises(OSError, match="disk full"):
        backup_database(engine, folder=tmp_path / "backups")
    engine.dispose()
    assert list((tmp_path / "backups").iterdir()) == []


def test_a_copy_that_differs_from_the_backup_is_not_called_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    create = "CREATE TABLE job (id INTEGER)"
    whole = make_backup(tmp_path, "whole.db", create, "INSERT INTO job VALUES (1), (2)")
    other = make_backup(tmp_path, "other.db", create)
    copyfile = shutil.copyfile
    monkeypatch.setattr(
        backup_module.shutil, "copyfile", lambda source, target: copyfile(other, target)
    )
    with pytest.raises(RestoreError, match="does not match"):
        restore_backup(whole, tmp_path / "restored", KEY)
    assert not (tmp_path / "restored").exists()


def test_a_backup_that_fails_the_integrity_check_is_refused(tmp_path: Path) -> None:
    """Every page decrypts and every table can be counted, but the content is not sound."""
    damaged = make_backup(
        tmp_path,
        "damaged.db",
        "CREATE TABLE job (id INTEGER, score INTEGER CHECK (score <= 100))",
        "PRAGMA ignore_check_constraints = ON",
        "INSERT INTO job VALUES (1, 900)",
    )
    with pytest.raises(RestoreError, match="integrity check"):
        restore_backup(damaged, tmp_path / "restored", KEY)
    assert not (tmp_path / "restored").exists()


def test_an_emptied_database_file_is_not_replaced_by_an_empty_one(tmp_path: Path) -> None:
    """After a full disk or a broken sync the file can be there with nothing in it."""
    store, path = InMemoryKeyStore(), tmp_path / "careerhub.db"
    engine = open_database(store, path)
    migrate(engine)
    (tmp_path / "backups").mkdir()
    backup_database(engine, folder=tmp_path / "backups")
    engine.dispose()
    path.write_bytes(b"")
    with pytest.raises(DataMissingError):
        open_database(store, path)


def test_a_file_emptied_while_the_app_runs_is_told(tmp_path: Path) -> None:
    store, path = InMemoryKeyStore(), tmp_path / "careerhub.db"
    engine = open_database(store, path, one_connection_per_use=True)
    migrate(engine)
    path.write_bytes(b"")
    with pytest.raises(DataMissingError, match="gone or empty"):
        engine.connect()
    engine.dispose()


def test_a_first_start_that_stopped_halfway_can_go_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty file with no backups holds nothing to lose."""
    store, path = InMemoryKeyStore(), tmp_path / "careerhub.db"
    open_database(store, path).dispose()
    path.write_bytes(b"")
    monkeypatch.setattr(storage, "_OPENED", set())  # as in the next command
    engine = open_database(store, path)
    migrate(engine)
    engine.dispose()
    assert path.stat().st_size > 0


WRITE_THEN_DIE = """
import os, signal, sys
from pathlib import Path
from careerhub.core.storage import open_engine
with open_engine(Path(sys.argv[1]), sys.stdin.read()).connect() as connection:
    connection.exec_driver_sql("CREATE TABLE written_last (id INTEGER)")
    connection.commit()
    os.kill(os.getpid(), signal.SIGKILL)
"""


def test_a_log_left_by_a_killed_process_is_no_sign_of_data(tmp_path: Path) -> None:
    """SQLite throws away the "-wal" beside a file of 0 bytes, and starts a new database."""
    store, path = InMemoryKeyStore(), tmp_path / "careerhub.db"
    engine = open_database(store, path)
    migrate(engine)
    (tmp_path / "backups").mkdir()
    backup_database(engine, folder=tmp_path / "backups")
    engine.dispose()
    command = [sys.executable, "-c", WRITE_THEN_DIE, str(path)]
    subprocess.run(command, input=store.get(DATABASE_KEY_NAME), text=True, check=False)
    assert Path(f"{path}-wal").stat().st_size > 0
    path.write_bytes(b"")
    with pytest.raises(DataMissingError):
        open_database(store, path)
