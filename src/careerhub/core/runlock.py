"""One pipeline run at a time (CH-274).

The nightly run, the catch-up and the midday refresh hold a lock on `run.lock` in the data folder
while they work. A second one that starts meanwhile stops (a nightly run first lets a refresh
finish), so a posting is never read (and
paid for) twice and a run that is working is never marked as failed. macOS releases the lock when
the process ends, however it ends, so a crash can't leave it stuck.
"""

from __future__ import annotations

import fcntl
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from careerhub.core.paths import data_dir

LOCK_FILENAME = "run.lock"
#: `running_step` holds the lock for an instant while it looks, so a run tries for a moment.
_TRIES, _PAUSE = 20, 0.05
#: How long a nightly run lets a refresh finish first: about two hours, in pauses, not on the clock.
_REFRESH_PAUSE, _REFRESH_TRIES = 10.0, 720


class RunInProgress(Exception):
    """Another nightly, catch-up or refresh run is working."""


def _open() -> int:
    return os.open(data_dir() / LOCK_FILENAME, os.O_RDWR | os.O_CREAT, 0o600)


def _locked(descriptor: int) -> bool:
    """Take the lock, trying for a moment; say whether it worked."""
    for attempt in range(_TRIES):
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if attempt < _TRIES - 1:
                time.sleep(_PAUSE)
    return False


@contextmanager
def only_run(step: str = "nightly", sleep: Callable[[float], None] | None = None) -> Iterator[None]:
    """Hold the lock for the length of a `step` run.

    Raises `RunInProgress` if another run has it. A nightly run waits for a refresh instead: the
    refresh only does part of the work, and when the Mac wakes macOS starts both at once, so giving
    way would lose the night.
    """
    pause = sleep or time.sleep
    descriptor = _open()
    try:
        for _ in range(_REFRESH_TRIES):
            if _locked(descriptor):
                break
            if step == "refresh" or running_step() not in ("refresh", None):
                raise RunInProgress("a run is in progress")
            pause(_REFRESH_PAUSE)
        else:
            raise RunInProgress("a refresh is still in progress")
        os.ftruncate(descriptor, 0)
        os.pwrite(descriptor, step.encode(), 0)
        yield
    finally:
        os.close(descriptor)  # this also releases the lock


def running_step() -> str | None:
    """Return the step of the run working right now ("nightly" or "refresh"), or None.

    It doesn't matter how long ago the run started: the Mac may have slept in between.
    """
    try:
        descriptor = _open()
    except OSError:
        return None
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return os.pread(descriptor, 20, 0).decode("ascii", "replace") or "nightly"
    finally:
        os.close(descriptor)
    return None


def run_is_alive() -> bool:
    """Say whether a run is working right now."""
    return running_step() is not None
