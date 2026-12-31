# 0001. Encrypted storage with SQLCipher, SQLAlchemy, and Alembic

- Status: Accepted
- Date: 2026-10-19
- Ticket: CH-12 (spike), for epic CH-11 (step 1)
- Deciders: Sam (owner), Leo (reviewer), Nicholas (approver)

## Context

Career Hub stores personal data: applications, contacts, interactions, assessments, and, later,
details derived from email. The PRD requires the database to be encrypted at rest, with the key in
the macOS Keychain, and requires schema changes to go through migrations. It also requires the code
to be readable and the setup to be simple for someone cloning the repo.

The open question was whether SQLCipher (an encrypted build of SQLite) works cleanly with SQLAlchemy
and Alembic on macOS, without asking users to compile anything.

## Decision

- Use **SQLCipher** through the **`sqlcipher3-wheels`** package, which ships prebuilt wheels (since CH-358: `sqlcipher3`, below).
- Use **SQLAlchemy 2.x** for data access and **Alembic** for migrations, with Alembic's batch mode
  for column changes (SQLite's way of altering tables).
- Open connections through a small factory that sets the key with `PRAGMA key` on every new
  connection. The key is **32 random bytes passed as a raw key** (`x'<64 hex>'`). It is generated
  once, stored in the Keychain, and never written to a file, a URL, or a log.
- Turn on `foreign_keys` and `WAL` journaling on every connection.
- Back up with **`VACUUM INTO`**, which produces a consistent, encrypted copy while the app runs.
- Rotate keys with **`PRAGMA rekey`** when needed.

## Evidence

The spike lives in [`spikes/ch-12-sqlcipher/`](../../spikes/ch-12-sqlcipher/). Its seven tests all
pass:

| Question | Result |
| --- | --- |
| Does the SQLAlchemy ORM read and write through SQLCipher? | Yes |
| Is the file unreadable as plain SQLite, with no plaintext in it? | Yes. No plaintext header; a test marker string does not appear in the bytes; Python's standard `sqlite3` refuses to open it |
| Does a wrong key fail loudly? | Yes, with "file is not a database" |
| Do Alembic migrations run up and down? | Yes, including batch-mode column changes, and the database stays encrypted afterward |
| Can the key be rotated in place? | Yes, with `PRAGMA rekey` |
| Do backups stay encrypted and restorable? | Yes, both `VACUUM INTO` and a file copy after a WAL checkpoint |
| Does Alembic's Operations API work for one-off changes? | Yes |

Prebuilt wheels exist for Python 3.12 and 3.13 on both Apple silicon (`macosx_11_0_arm64`) and Intel
Macs (`macosx_10_13_x86_64`), so users don't need Homebrew or a compiler.

Tested versions: SQLCipher with SQLite 3.51.1, SQLAlchemy 2.1.5, Alembic 1.20.0, Python 3.13,
on Linux. CI runs the same spike tests on macOS, which closes the gap between the spike machine and
the target platform.

## Alternatives considered

- **Plain SQLite inside an encrypted APFS volume** (the PRD's fallback). Works, but encryption
  depends on the user setting up and mounting a volume, and the database is readable whenever the
  volume is mounted. Kept as a fallback only.
- **Encrypting individual fields in the application.** Leaves table structure and metadata
  readable, and makes searching and sorting encrypted fields hard.
- **`pysqlcipher3`.** Requires building against a system SQLCipher library, which means Homebrew
  and a compiler for every user.
- **Passing the key in the SQLAlchemy URL** (`sqlite+pysqlcipher://:key@/path`). Puts the key in a
  string that is easy to log by accident. Rejected in favor of the connection factory.

## Consequences

- `careerhub.core.storage` (CH-37) implements the connection factory and is the only place that
  opens the database.
- `careerhub.core.secrets` (CH-36) creates and reads the key from the Keychain.
- Migrations must use batch mode for any column change; the migration template sets
  `render_as_batch=True`.
- SQLCipher logs its own error lines when a wrong key is used. They contain no secrets, but the app
  sets `PRAGMA cipher_log_level = NONE` to keep its logs clean. Confirmed in CH-37 with SQLCipher
  4.12.0, and covered by a test.
- Backups (CH-15) use `VACUUM INTO`.
- If `sqlcipher3` (before CH-358: `sqlcipher3-wheels`) stops publishing wheels for a new Python version, we pin Python to the last
  supported version until it catches up, or fall back to the encrypted volume.

**Changed Dec 27, 2026 (CH-321): a missing database or key is never quietly replaced.** When
`careerhub.db` is gone but backups exist, or either exists and the Keychain has no key, `open_database`
stops and says what to do. Before, it made a new, empty database (a restore stopped halfway was
enough), and each night's backup of it then pushed out a good one. Pruning also keeps the last backup of
each of the last `backup_keep` days, so runs by hand in one day don't push out the older days. The
switch-over that `hub backup restore` prints is one command that copies first.

## Amendment (CH-358, Dec 31, 2026): the original package, for a fixed SQLite

SQLite 3.51.3 fixed the "WAL-reset" bug (https://sqlite.org/news.html, March 2026): in WAL mode, a write and a checkpoint at the same
moment can, rarely, lose pages without an error. Versions from 3.7.0 to 3.51.2 have it. Career Hub uses WAL mode with several programs
at once, and `sqlcipher3-wheels` 0.5.7, its last release, bundles 3.51.1.

- We use **`sqlcipher3`** instead, the project that package was made from. It now ships wheels for the same Macs and Python versions.
- Locked at 0.6.4 (SQLite 3.53.4, SQLCipher 4.19.0), out since October, not the newest, which is days old.
- The file format is the same. Databases and backups were opened and written in both directions between the two, with SQLite's and
  SQLCipher's integrity checks passing, so going back is possible too.
  That check was made by hand on Dec 31, on Linux: databases stay out of this repository, so no old file is kept for a test.
- `tests/core/test_sqlite_version.py` fails for an SQLite with the bug.
- Both packages install into one folder, `sqlcipher3`. `uv run` after a `git pull` adds the new one and leaves the old one recorded; the
  next plain `uv sync` removes the old one, and the folder with it. `uv sync --reinstall-package sqlcipher3` is right from every
  state (tested), so the update steps use it, and the app names it when the package is missing.
