"""Finding text the way people type it: "zurich" finds "Zürich" (CH-279).

SQLite's own `lower()` and `LIKE` only fold A to Z, so a search for "ørsted" missed "Ørsted". Every
connection gets a `fold` function (`core/storage.py`), and `contains` uses it on both sides.
"""

from __future__ import annotations

import unicodedata
from typing import Any

from sqlalchemy import ColumnElement, func

# Letters that Unicode does not split into a base letter plus an accent, so NFKD alone leaves them.
NO_DECOMPOSITION = str.maketrans(
    {"ł": "l", "ø": "o", "đ": "d", "ß": "ss", "æ": "ae", "œ": "oe"}
    | {"ð": "d", "þ": "th", "ı": "i", "ə": "e"}  # Icelandic, Turkish, Azerbaijani
)


def fold(text: str) -> str:
    """Lowercase `text` and drop accents: "Zürich" equals "Zurich", "Łódź" equals "Lodz"."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.translate(NO_DECOMPOSITION)


def contains(column: Any, text: str) -> ColumnElement[bool]:
    """Return SQL that says whether `column` contains `text`, ignoring case and accents.

    A typed % or _ matches itself, not everything.
    """
    typed = fold(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    found: ColumnElement[bool] = func.fold(column).like(f"%{typed}%", escape="\\")
    return found
