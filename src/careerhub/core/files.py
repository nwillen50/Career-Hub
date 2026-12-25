"""Writing files that hold personal data."""

from __future__ import annotations

import contextlib
import os
import tempfile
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
