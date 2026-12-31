"""Writing files that hold personal data."""

from __future__ import annotations

import contextlib
import os
import tempfile
from datetime import datetime
from pathlib import Path


def write_private(path: Path, text: str) -> None:
    """Write `text` to `path`, whole or not at all, so that only the user can ever read it.

    The text goes to a temporary file beside `path`, which then takes its place. A full disk or a
    crash leaves the old file as it was, never an empty or half-written one (CH-273). The temporary
    file has mode 600 from the start, so there is no moment when another user could read it. If
    `path` is a link, the file it points to is replaced and the link stays.
    """
    target = Path(os.path.realpath(path))
    descriptor, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(name, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise


def free_backup_name(path: Path, when: datetime) -> Path:
    """Return an unused `.before-<time>` name beside `path` (a counter breaks ties)."""
    base = f"{path.name}.before-{when:%Y%m%d-%H%M%S-%f}"
    candidate = path.with_name(base)
    counter = 1
    while candidate.exists():
        counter += 1
        candidate = path.with_name(f"{base}-{counter}")
    return candidate
