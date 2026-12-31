"""The SQLite inside SQLCipher must be free of a bug that damages data (CH-358)."""

from __future__ import annotations

import subprocess
import sys

import sqlcipher3


def test_the_bundled_sqlite_has_the_wal_reset_fix() -> None:
    """SQLite 3.7.0 to 3.51.2 can lose pages when a write meets a checkpoint (ADR-0001)."""
    assert sqlcipher3.sqlite_version_info >= (3, 51, 3)


def test_a_missing_package_says_what_to_run() -> None:
    code = "import sys; sys.modules['sqlcipher3'] = None; import careerhub.core.storage"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert done.returncode != 0
    assert "uv sync --group dev --reinstall-package sqlcipher3" in done.stderr
