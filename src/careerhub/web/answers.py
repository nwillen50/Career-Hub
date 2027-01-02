"""Pages that answer a form, kept for a while so that Back and reload can show them (CH-370).

A browser can't show the answer to a sent form again: Back to "Please fix this" gave an error page,
and what was typed there was lost. So such a page gets an address of its own, and the browser is
sent there. The pages are in memory only, belong to one session, and the oldest go first.
"""

from __future__ import annotations

import secrets
from collections import OrderedDict

#: How many pages are kept in all.
MAX_KEPT = 30
#: The name in the address: "/add-job?shown=...".
PARAMETER = "shown"


class KeptAnswers:
    """The last pages that answered a form, by session, path and a random key."""

    def __init__(self) -> None:
        """Start with none."""
        self._pages: OrderedDict[tuple[str, str, str], bytes] = OrderedDict()

    def keep(self, session: str, path: str, page: bytes) -> str:
        """Keep a page and return the address that shows it again."""
        key = secrets.token_urlsafe(12)
        self._pages[session, path, key] = page
        while len(self._pages) > MAX_KEPT:
            self._pages.popitem(last=False)
        return f"{path}?{PARAMETER}={key}"

    def find(self, session: str, path: str, key: str | None) -> bytes | None:
        """Return a kept page of this session, or None when there is none (any more)."""
        return self._pages.get((session, path, key)) if key else None

    def forget(self, session: str) -> None:
        """Drop the pages of a session that ended."""
        for kept in [name for name in self._pages if name[0] == session]:
            del self._pages[kept]
