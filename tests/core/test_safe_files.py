"""A full disk or a crash never costs a file that was fine (CH-273)."""

from __future__ import annotations

import shlex
import signal
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from careerhub.cli import _find_boards, main
from careerhub.core.backup import RestoreError, backup_database, list_backups, restore_backup
from careerhub.core.files import write_private
from careerhub.core.migrate import migrate
from careerhub.core.models import Company
from careerhub.core.secrets import DATABASE_KEY_NAME, InMemoryKeyStore, new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.targets import (
    Target,
    copy_targets,
    load_targets,
    save_changes,
    save_targets,
)

DAY = datetime(2026, 1, 1, tzinfo=UTC)


@contextmanager
def small_disk(limit: int) -> Iterator[None]:
    """Make any write past `limit` bytes fail, as on a full disk."""
    import resource

    old_handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
        signal.signal(signal.SIGXFSZ, old_handler)


def test_a_failed_backup_never_pushes_out_a_good_one(tmp_path: Path) -> None:
    key, folder = new_database_key(), tmp_path / "backups"
    folder.mkdir()
    engine = open_engine(tmp_path / "live.db", key)
    migrate(engine)
    with session_factory(engine)() as session:
        session.add_all([Company(name=f"C{i}" * 20, name_key=f"c{i}") for i in range(3000)])
        session.commit()
    good = [backup_database(engine, 3, folder, DAY + timedelta(days=n)) for n in range(3)]
    (folder / "careerhub-20251231T000000Z.db").touch()  # what an older version left behind
    for n in (3, 4):
        with small_disk(200_000), pytest.raises(Exception):  # noqa: B017, PT011
            backup_database(engine, 3, folder, DAY + timedelta(days=n))
    assert list_backups(folder) == good
    (folder / "careerhub-20260106T000000Z.db.partial").write_text("killed partway")
    newest = backup_database(engine, 3, folder, DAY + timedelta(days=5))
    assert list_backups(folder) == [*good[1:], newest]
    assert not list(folder.glob("*.partial*"))
    assert restore_backup(newest, tmp_path / "new", key).counts["company"] == 3000


def test_an_empty_backup_is_not_called_a_good_one(tmp_path: Path) -> None:
    empty = tmp_path / "careerhub-20260101T000000Z.db"
    empty.touch()
    with pytest.raises(RestoreError, match="empty"):
        restore_backup(empty, tmp_path / "new", new_database_key())
    assert not (tmp_path / "new").exists()


def test_the_printed_restore_steps_work_after_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """After a crash SQLite's -wal file is still there, and it blocked the restored database."""
    data = tmp_path / "Application Support"
    data.mkdir()
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(data))
    key, store = new_database_key(), InMemoryKeyStore()
    store.set(DATABASE_KEY_NAME, key)
    live = data / "careerhub.db"
    engine = open_engine(live, key)
    migrate(engine)
    backup_database(engine)
    engine.dispose()
    crash = (
        "import os, signal, sys; from pathlib import Path\n"
        "from careerhub.core.models import Company\n"
        "from careerhub.core.storage import open_engine, session_factory\n"
        "s = session_factory(open_engine(Path(sys.argv[1]), sys.argv[2]))()\n"
        "s.add(Company(name='x', name_key='x')); s.commit(); os.kill(os.getpid(), signal.SIGKILL)"
    )
    subprocess.run([sys.executable, "-c", crash, str(live), key], check=False)
    assert (data / "careerhub.db-wal").exists()
    main(["backup", "list"], store)
    pasted = capsys.readouterr().out.split("  (")[0]

    assert (
        main(["backup", "restore", *shlex.split(pasted), "--to", str(tmp_path / "new")], store) == 0
    )
    steps = [line for line in capsys.readouterr().out.splitlines() if line.startswith("  ")]
    subprocess.run(["sh", "-e", "-c", "\n".join(steps)], check=True)
    assert main(["sources", "list"], store) == 0
    assert (next(data.glob("replaced-*")) / "careerhub.db-wal").exists()


def test_a_private_file_is_replaced_whole_or_not_at_all(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text("old", encoding="utf-8")
    real.chmod(0o644)
    link = tmp_path / "link.json"
    link.symlink_to(real)
    with small_disk(4096), pytest.raises(OSError):
        write_private(link, "x" * 100_000)
    assert real.read_text(encoding="utf-8") == "old"
    write_private(link, "new")
    assert link.is_symlink() and real.read_text(encoding="utf-8") == "new"
    assert real.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["link.json", "real.json"]


def test_find_boards_keeps_what_changed_during_the_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("careerhub.modules.jobs.find_boards.time.sleep", lambda seconds: None)
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    save_targets([Target(name="Zorbex", enabled=True)])

    def reply(request: httpx.Request) -> httpx.Response:
        if len(load_targets()) == 1:  # the user presses Follow in the browser meanwhile
            save_targets([*load_targets(), Target(name="Followed In Browser", enabled=True)])
        return httpx.Response(404)

    with session_factory(engine)() as session:
        _find_boards(session, httpx.Client(transport=httpx.MockTransport(reply)))
    assert [t.name for t in load_targets()] == ["Zorbex", "Followed In Browser"]


def test_only_the_changed_fields_are_saved(tmp_path: Path) -> None:
    path = tmp_path / "targets.yaml"
    mine = [Target(name="A", enabled=True), Target(name="Gone", enabled=True)]
    before = copy_targets(mine)
    save_targets([Target(name="A", enabled=False)], path)  # switched off, and one removed
    mine[0].board_kind, mine[0].board = "lever", "a"
    mine.append(Target(name="New", enabled=True))
    save_changes(before, mine, path)
    assert load_targets(path) == [
        Target(name="A", enabled=False, board_kind="lever", board="a"),
        Target(name="New", enabled=True),
    ]


def test_two_entries_with_one_name_both_stay(tmp_path: Path) -> None:
    path = tmp_path / "targets.yaml"
    both = [
        Target(name="Acme", board_kind="greenhouse", board="acme", enabled=True),
        Target(name="Acme", board_kind="lever", board="acme-labs", enabled=True),
    ]
    save_targets(both, path)
    save_changes(copy_targets(both), both, path)
    assert load_targets(path) == both
