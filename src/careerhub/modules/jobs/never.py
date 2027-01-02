"""The sites Career Hub never requests: LinkedIn and Handshake (PRD, non-goals).

Every place that could send a request asks here first, so there is one list and one way to read an
address. The host is taken the way the HTTP client itself will use it: `httpx` turns
"linkedin\u3002com" (with an ideographic full stop) into "linkedin.com" before connecting, so
comparing the text as typed would let it through (CH-267).
"""

from __future__ import annotations

import httpx

NEVER_HOSTS = ("lnkd.in", "handshake.com")
#: Their sites in every country: "linkedin.cn", "app.joinhandshake.co.uk" (CH-357).
NEVER_NAMES = frozenset(("linkedin", "joinhandshake"))


def request_host(url: str) -> str | None:
    """Return the host a request to `url` would go to, or None if it is not a web address."""
    try:
        return httpx.URL(url).raw_host.decode("ascii").lower().rstrip(".")
    except (httpx.InvalidURL, ValueError):
        return None


def is_never_requested(url: str) -> bool:
    """Say whether `url` is on a site this program must not request.

    A link without "https://" counts too, and one that can't be read is never requested.
    """
    text = url.strip()
    host = request_host(text if "//" in text else "//" + text)
    if host is None or NEVER_NAMES & set(host.split(".")):
        return True
    return any(host == site or host.endswith("." + site) for site in NEVER_HOSTS)
