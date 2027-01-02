"""Is the Mac plugged in, and does it stay awake during a run? (CH-163, CH-277).

The PRD says the full overnight run happens only when plugged in.
launchd has no power condition, so `hub nightly --if-plugged-in` asks macOS itself with
`pmset -g batt`. The text parsing is a pure function, tested with saved sample outputs. If the
power source can't be read, the job runs anyway: a check that fails must never mean "never run".

`keep_awake` holds off idle sleep while a run works, with macOS's own `caffeinate`. It changes no
setting and ends with the run. A closed lid still puts the Mac to sleep.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import Any, Literal

PowerSource = Literal["ac", "battery", "unknown"]


def parse_power_source(output: str) -> PowerSource:
    """Read the first line of `pmset -g batt`, such as "Now drawing from 'AC Power'"."""
    first = output.strip().splitlines()[0].lower() if output.strip() else ""
    if "ac power" in first:
        return "ac"
    if "battery power" in first or "ups power" in first:
        return "battery"
    return "unknown"


def read_power_source() -> PowerSource:
    """Ask macOS where power comes from. Off a Mac, or if the command fails: "unknown"."""
    if sys.platform != "darwin":
        return "unknown"
    try:
        done = subprocess.run(
            ["pmset", "-g", "batt"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return parse_power_source(done.stdout) if done.returncode == 0 else "unknown"


@contextmanager
def keep_awake(spawn: Callable[..., Any] = subprocess.Popen) -> Iterator[None]:
    """Keep the Mac from going to sleep on its own while the block runs (does nothing elsewhere).

    `-s` holds it on power, also when it woke with a dark screen, where `-i` does nothing (CH-381);
    `-i` is for a run on battery. `-w` ties `caffeinate` to this process, so it also ends if the run
    is killed. If it can't be started, the run goes on without it.
    """
    helper = None
    if sys.platform == "darwin":
        with suppress(OSError):
            helper = spawn(["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())])
    try:
        yield
    finally:
        if helper is not None:
            with suppress(OSError, subprocess.SubprocessError):
                helper.terminate()
                helper.wait(timeout=5)
