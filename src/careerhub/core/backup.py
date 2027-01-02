"""Encrypted backups of the database.

`backup_database` writes a consistent copy with SQLite's `VACUUM INTO`, which works while the app
is running and keeps the copy encrypted with the same key (ADR-0001). Backups live in a
`backups` folder inside the data folder and are named `careerhub-<UTC date and time>.db`.

A backup is written under another name first and gets its real name once it is complete, so one that
failed (a full disk) is never listed and never pushes out a good one (CH-273). Pruning
removes older files, but only files this module named itself in its own backups folder;
nothing else is ever touched.

`restore_backup` copies a backup into a NEW folder, opens the copy with the key, and compares row
counts with the backup itself. It never writes over the live database (CH-166).
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import Engine
from sqlalchemy.exc import DatabaseError

from careerhub.core.models import utcnow
from careerhub.core.paths import data_dir
from careerhub.core.storage import WrongKeyError, open_engine

_NAME = re.compile(r"^careerhub-\d{8}T\d{6}Z\.db$")
#: A backup still being written, or left behind by one that was killed.
_PARTIAL = re.compile(r"^careerhub-\d{8}T\d{6}Z\.db\.partial(?:-journal)?$")


def backups_dir() -> Path:
    """Return the backups folder inside the data folder, created private if needed."""
    folder = data_dir() / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    folder.chmod(0o700)
    return folder


def list_backups(folder: Path | None = None) -> list[Path]:
    """Return this module's backup files in `folder`, oldest first.

    An empty file is left out: older versions left one when a backup failed.
    """
    folder = folder or backups_dir()
    return sorted(p for p in folder.iterdir() if _NAME.match(p.name) and p.stat().st_size > 0)


class BackupExistsError(FileExistsError):
    """Another run made a backup in the same second, so there is one."""


def backup_database(
    engine: Engine,
    keep: int = 7,
    folder: Path | None = None,
    now: datetime | None = None,
) -> Path:
    """Write an encrypted backup, remove old ones (see `_prune`), and return the new file."""
    if keep < 1:
        raise ValueError("keep must be at least 1")
    folder = folder or backups_dir()
    stamp = (now or utcnow()).strftime("%Y%m%dT%H%M%SZ")
    target = folder / f"careerhub-{stamp}.db"
    if target.exists():
        raise BackupExistsError(f"A backup named {target.name} already exists.")
    for left in [path for path in folder.iterdir() if _PARTIAL.match(path.name)]:
        left.unlink()  # from a backup that was killed partway
    partial = target.with_name(target.name + ".partial")
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("VACUUM INTO ?", (str(partial),))
        partial.chmod(0o600)
        os.replace(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    _prune(folder, keep)
    return target


def _prune(folder: Path, keep: int) -> None:
    """Remove all but the newest `keep` backups and the newest one of each of the last `keep` days.

    Without the second rule, a few runs by hand in one day would push out every older day (CH-321).
    """
    found = list_backups(folder)
    last_of_day = {path.name[: len("careerhub-YYYYMMDD")]: path for path in found}
    kept = {*found[-keep:], *list(last_of_day.values())[-keep:]}
    for path in found:
        if path not in kept:
            path.unlink()


class RestoreError(Exception):
    """A backup could not be restored. The message never includes row contents."""


@dataclass(frozen=True)
class RestoreReport:
    """What `restore_backup` made: the new file and how many rows each table holds."""

    path: Path
    counts: dict[str, int]


def _table_counts(engine: Engine) -> dict[str, int]:
    """Return the row count of every table, or raise RestoreError if the file is damaged."""
    with engine.connect() as connection:
        check = connection.exec_driver_sql("PRAGMA integrity_check").scalars().all()
        if check != ["ok"]:
            raise RestoreError("The backup failed SQLite's integrity check.")
        names = connection.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        ).scalars()
        return {
            name: int(connection.exec_driver_sql(f'SELECT count(*) FROM "{name}"').scalar_one())
            for name in list(names)
        }


def _sha256(path: Path) -> str:
    """Return the SHA-256 of a file's bytes (read in chunks)."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def restore_backup(backup: Path, to_folder: Path, key: str) -> RestoreReport:
    """Copy `backup` into the new folder `to_folder` and check the copy.

    `to_folder` must not exist yet, so a restore can never replace the live database. The backup
    itself is only read as plain bytes (never opened as a database, which would add side files
    next to it). The copy must be byte-identical to it, open with `key`, pass SQLite's integrity
    check, and have a row count for every table. On any failure the folders this call made are
    removed again.
    """
    if not backup.is_file():
        raise RestoreError(f"{backup.name} is not a file.")
    if to_folder.exists() or to_folder.is_symlink():
        raise RestoreError("The target folder already exists; choose a new folder.")
    first_new = next(p for p in [to_folder, *to_folder.parents] if p.parent.exists())
    try:
        to_folder.mkdir(mode=0o700, parents=True)
    except OSError:
        raise RestoreError("The new folder could not be created there.") from None
    target = to_folder / "careerhub.db"
    engine = None
    try:
        shutil.copyfile(backup, target)
        target.chmod(0o600)
        if _sha256(target) != _sha256(backup):
            raise RestoreError("The copy does not match the backup.")
        engine = open_engine(target, key)
        counts = _table_counts(engine)
        if not counts:
            raise RestoreError("The backup is empty. Choose another one (hub backup list).")
        engine.dispose()
        engine = None
    except Exception as error:
        if engine is not None:
            engine.dispose()
        shutil.rmtree(first_new, ignore_errors=True)
        if isinstance(error, OSError):  # the disk is full, or a file can't be read
            raise RestoreError(f"The copy could not be made ({error.strerror}).") from None
        if isinstance(error, DatabaseError):
            raise RestoreError("The backup is damaged. Try an older one.") from None
        if isinstance(error, WrongKeyError):
            raise WrongKeyError(
                "The backup could not be opened: it is damaged, or was made with another key. Try "
                "an older one."
            ) from None
        raise
    return RestoreReport(path=target, counts=counts)
