"""The SQLite inside SQLCipher must be free of a bug that damages data (CH-358)."""

from __future__ import annotations

import sqlcipher3


def test_the_bundled_sqlite_has_the_wal_reset_fix() -> None:
    """SQLite 3.7.0 to 3.51.2 can lose pages when a write meets a checkpoint (ADR-0001)."""
    assert sqlcipher3.sqlite_version_info >= (3, 51, 3)
