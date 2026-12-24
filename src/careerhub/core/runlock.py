"""One pipeline run at a time (CH-274).

The nightly run, the catch-up and the midday refresh hold a lock on `run.lock` in the data folder
while they work. A second one that starts meanwhile stops at once, so a posting is never read (and
paid for) twice and a run that is working is never marked as failed. macOS releases the lock when
the process ends, however it ends, so a crash can't leave it stuck.
"""

from __future__ import annotations

import fcntl
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager

from careerhub.core.paths import data_dir

LOCK_FILENAME = "run.lock"
#: `run_is_alive` holds the lock for an instant while it looks, so a run tries for a moment.
_TRIES, _PAUSE = 20, 0.05


class RunInProgress(Exception):
    """Another nightly, catch-up or refresh run is working."""


def _open() -> int:
    return os.open(data_dir() / LOCK_FILENAME, os.O_RDWR | os.O_CREAT, 0o600)


@contextmanager
def only_run() -> Iterator[None]:
    """Hold the lock for the length of a run. Raises `RunInProgress` if another run has it."""
    descriptor = _open()
    try:
        for attempt in range(_TRIES):
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == _TRIES - 1:
                    raise RunInProgress("a run is in progress") from None
                time.sleep(_PAUSE)
        yield
    finally:
        os.close(descriptor)  # this also releases the lock


def run_is_alive() -> bool:
    """Say whether a run is working right now, however long ago it started (the Mac may sleep)."""
    try:
        descriptor = _open()
    except OSError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False
