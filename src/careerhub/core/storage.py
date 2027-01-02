"""Opens Career Hub's encrypted database. This is the only code that does.

The database is SQLite encrypted with SQLCipher (ADR-0001). Every connection sets the key first,
then a few settings:

- ``foreign_keys = ON`` so references between tables are enforced
- ``journal_mode = WAL`` so reading while the pipeline writes doesn't block
- ``busy_timeout`` so a second process waits briefly instead of failing at once
- SQLCipher's own logging off, so a wrong key doesn't print to the terminal

Connections are opened and closed one at a time (CH-293): SQLite 3.51.1 could freeze the whole
process when one thread closed a connection while another opened one. Later ones may too.

Typical use::

    engine = open_database(KeychainKeyStore())
    Session = session_factory(engine)
    with Session() as session:
        ...
"""

from __future__ import annotations

import errno
import fcntl
import os
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

try:
    import sqlcipher3
except ModuleNotFoundError:  # an update that began with `uv run` can lose it (CH-358)
    raise ModuleNotFoundError(
        "The database package is missing from this folder's environment. Your data is fine. Run: "
        "uv sync --group dev --reinstall-package sqlcipher3",
        name="sqlcipher3",
    ) from None
from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from careerhub.core.paths import database_path
from careerhub.core.search import fold
from careerhub.core.secrets import (
    DATABASE_KEY_NAME,
    SERVICE_NAME,
    KeyStore,
    get_or_create_database_key,
    is_valid_database_key,
)

#: How long a connection waits for another process's lock before giving up, in milliseconds.
BUSY_TIMEOUT_MS = 5_000

# Only the user may read or write the database file (rw-------).
_PRIVATE_FILE_MODE = 0o600


#: Held while a connection is opened or closed. SQLite takes two of its own locks in opposite order
#: in those two places; the threads then wait for each other for ever, and Python with them.
_OPENING_OR_CLOSING = threading.RLock()


class _Connection(sqlcipher3.Connection):  # type: ignore[misc]  # the package has no types
    """A connection that is never closed while another one is being opened."""

    def close(self) -> None:
        """Close the connection, waiting for any other to finish opening or closing."""
        with _OPENING_OR_CLOSING:
            super().close()


#: The databases this process has opened. One that is gone since then is never made again (CH-321).
_OPENED: set[str] = set()


class StorageError(Exception):
    """Base class for problems opening the database."""


class DataMissingError(StorageError):
    """The database, or the key to it, is gone, while other files show there was one."""


class WrongKeyError(StorageError):
    """The key doesn't open this database (or the file isn't a Career Hub database)."""


class CantOpenError(StorageError):
    """The database can't be opened now, though the key may be right: a full disk, or a lock."""


class DiskFullError(StorageError):
    """Something couldn't be written, because the disk is full."""


class DamagedError(StorageError):
    """A part of the database can't be read any more."""


#: With less free space than this, a failed read or write is put down to the full disk.
_HARDLY_ANY_SPACE = 1_000_000


def storage_problem(error: BaseException) -> StorageError | None:
    """Return a full disk or a damaged database in plain words, or None for another error (CH-378).

    SQLAlchemy reports both as the error of whatever statement came first, with its text.
    """
    if isinstance(error, StorageError):
        return error
    said = str(error.orig) if isinstance(error, DBAPIError) else ""
    full = "disk is full" in said or (isinstance(error, OSError) and error.errno == errno.ENOSPC)
    if "disk I/O error" in said:  # also what SQLite says when it can't make its side files
        full = shutil.disk_usage(database_path().parent).free < _HARDLY_ANY_SPACE
    if full:
        return DiskFullError("The disk is full, so nothing more was saved. Free some space.")
    # After a damaged page, SQLite refuses every write with "attempt to write a readonly database".
    if any(sign in said for sign in ("malformed", "readonly database", "disk I/O error")):
        return DamagedError(
            "A part of your database can't be read. Your backups are not touched. Run "
            "`hub backup list`, then `hub backup restore <file> --to <new folder>` with the newest."
        )
    return None


def open_engine(path: Path, key: str, one_connection_per_use: bool = False) -> Engine:
    """Return a SQLAlchemy engine for the encrypted database at ``path``.

    The file is created if it doesn't exist. The key is checked on every new connection, so a
    wrong key fails here rather than on the first query.

    By default one connection is kept per thread; ``one_connection_per_use=True`` uses none kept
    (a web server's worker threads would otherwise leave connections the pool cannot close).

    Raises:
        ValueError: ``key`` is not a valid database key.
        WrongKeyError: the key doesn't open an existing database at ``path``.
        CantOpenError: something else is in the way, such as a full disk.

    """
    if not is_valid_database_key(key):
        # The message never includes the key itself.
        raise ValueError("The database key must be 64 lowercase hexadecimal characters.")

    def connect() -> sqlcipher3.Connection:
        with _OPENING_OR_CLOSING:
            return _open()

    def _open() -> sqlcipher3.Connection:
        if str(path) in _OPENED and _is_gone(path):  # moved away while the web app runs (CH-321)
            raise DataMissingError(
                f"{path.name} in {path.parent} is gone or empty, so no empty one was made. Put it "
                "back, or restore a backup (`hub backup list`), then start again."
            )
        conn = None
        try:
            _make_private(path)  # a file copied back may be read-only, which looks like damage
            conn = sqlcipher3.connect(str(path), factory=_Connection)
            _prepare(conn)
        except sqlcipher3.OperationalError as error:  # a wrong key is "file is not a database"
            if conn is not None:
                conn.close()
            raise CantOpenError(
                f"{path.name} can't be opened now ({error}). Your data and its key are not the "
                "problem. If the disk is full, free some space; then try again."
            ) from None
        except sqlcipher3.DatabaseError:
            if conn is not None:
                conn.close()
            raise WrongKeyError(
                f"The database key doesn't open {path.name}. If the key in the Keychain was "
                "changed or replaced, restore it or restore the database from a backup."
            ) from None
        _make_private(path)
        _OPENED.add(str(path))
        return conn

    def _prepare(conn: sqlcipher3.Connection) -> None:
        """Give a new connection the key, check it, and set how it works."""
        conn.execute("PRAGMA cipher_log_level = NONE")
        # x'...' passes the key as raw bytes, skipping the slow password-stretching step that
        # only human-chosen passwords need.
        conn.execute(f"PRAGMA key = \"x'{key}'\"")
        conn.create_function("fold", 1, lambda t: None if t is None else fold(str(t)))
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")

    pool: dict[str, Any] = {"poolclass": NullPool} if one_connection_per_use else {}
    # Without hide_parameters, an error such as "database is locked" shows what was being saved.
    engine = create_engine(
        "sqlite://", creator=connect, module=sqlcipher3.dbapi2, hide_parameters=True, **pool
    )

    # Open one connection now so the file exists (with private permissions) and a wrong key is
    # reported immediately.
    with engine.connect():
        pass
    return engine


def _is_gone(path: Path) -> bool:
    """Say whether the database is missing, or there with nothing in it (CH-375).

    A full disk or a broken sync can leave a file of 0 bytes. SQLite takes it for a new database, so
    an empty one took the place of yours, and its backups pushed out the good ones. A "-wal" file
    left beside it doesn't help: SQLite throws it away.
    """
    return not (path.exists() and path.stat().st_size)


def _make_private(path: Path) -> None:
    """Limit the database and SQLite's side files to the current user (rw-------).

    In WAL mode SQLite keeps two extra files next to the database, ``-wal`` and ``-shm``. They
    are created with default permissions, so they're tightened here along with the main file.
    """
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if candidate.exists():
            os.chmod(candidate, _PRIVATE_FILE_MODE)


def open_database(
    store: KeyStore, path: Path | None = None, one_connection_per_use: bool = False
) -> Engine:
    """Open the user's database, creating the key and the file on first use.

    ``path`` defaults to ``careerhub.db`` in the data folder (see ``careerhub.core.paths``).
    ``one_connection_per_use`` opens a fresh connection for each session and closes it after, which
    a server answering requests on many threads needs.

    Raises `DataMissingError`, making nothing, when the file or its key is gone but was there
    before: a new, empty database would take the old one's place, and its backups would push out the
    good ones (CH-321).
    """
    path = path if path is not None else database_path()
    if not path.exists():
        with _one_at_a_time(path.parent):  # the second of two first commands finds the first's key
            return _open_or_create(store, path, one_connection_per_use)
    return _open_or_create(store, path, one_connection_per_use)


@contextmanager
def _one_at_a_time(folder: Path) -> Iterator[None]:
    """Hold a lock in `folder`: two processes must not each make a key for a new database.

    The key saved last would win, and might not be the one the file was made with (CH-356).
    """
    descriptor = os.open(folder / "setup.lock", os.O_RDWR | os.O_CREAT, _PRIVATE_FILE_MODE)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)  # this also releases the lock


def _open_or_create(store: KeyStore, path: Path, one_connection_per_use: bool) -> Engine:
    """Do the work of `open_database`."""
    from careerhub.core.backup import list_backups  # it needs this module

    folder = path.parent / "backups"
    backups = folder.is_dir() and bool(list_backups(folder))
    if _is_gone(path) and backups:
        what = "is empty (0 bytes)" if path.exists() else "is missing"
        raise DataMissingError(
            f"{path.name} {what} in {path.parent}, but it has backups, so no empty one was "
            "made. Run `hub backup list` and `hub backup restore <file> --to <new folder>`. To "
            "start over instead, move the backups folder somewhere else first."
        )
    if (path.exists() or backups) and store.get(DATABASE_KEY_NAME) is None:
        raise DataMissingError(
            "The Keychain has no key for your database, so it can't be opened. On a new Mac, copy "
            f"the {DATABASE_KEY_NAME!r} item of {SERVICE_NAME!r} from the old Mac's Keychain "
            "Access. No new key was made: it could not open your data. To start over without that "
            f"data, move {path.name} and the backups folder in {path.parent} somewhere else first."
        )
    key = get_or_create_database_key(store)
    return open_engine(path, key, one_connection_per_use)


def session_factory(engine: Engine) -> sessionmaker[Session]:
    """Return a factory for ORM sessions on ``engine``.

    ``expire_on_commit=False`` keeps objects readable after a commit, which suits short
    pipeline steps that commit and then report what they wrote.
    """
    return sessionmaker(bind=engine, expire_on_commit=False)
