"""Follow one company from its own careers page (CH-188).

`hub targets add <name> --careers-url <url>` fetches that one page once (no crawling, `robots.txt`
honored, LinkedIn and Handshake never) and looks for an embedded job board of a system Career Hub
can read: Greenhouse, Lever, or Ashby. That gives the exact board name instead of a guess. A page
on a system we cannot read (Workday and the like) is recorded on the target as "board not
supported", so the gap shows on System status; jobs there can still be pasted one by one. A board
that is found becomes a *proposed* source, like every other source: nothing is fetched from it
until the user approves it. Without a careers page, the company's name is used to guess boards
(`find_boards`), as before.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
from sqlalchemy.orm import Session

from careerhub.core.names import company_key
from careerhub.modules.jobs.find_boards import BoardHit, find_boards, how_to_add
from careerhub.modules.jobs.lever import EU_HOST
from careerhub.modules.jobs.never import is_never_requested, request_host
from careerhub.modules.jobs.robots import Robots, parse_robots
from careerhub.modules.jobs.sources import (
    approval_note,
    is_rejected,
    propose_source,
    rejected_boards,
)
from careerhub.modules.jobs.targets import Target

#: The name a site's robots.txt can give rules for.
PROGRAM = "CareerHub"
USER_AGENT = f"{PROGRAM}/1.0 (personal job search tool; reads one careers page)"
TIMEOUT_SECONDS = 15.0
MAX_BYTES = 1_000_000
MAX_ROBOTS_BYTES = 500_000
MAX_REDIRECTS = 3

#: A board's name as the page writes it, up to the end of that part of the address. The whole name
#: must be one we can read: "fireworks.ai" is not the board "fireworks" (CH-230).
_TOKEN = r"([^\s\"'<>/?#&\\`(),;{}|\[\]]{1,200})"
_BOARD_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{1,59}")
#: Where an embedded board shows up in a page: a link, an iframe, or a script.
_GREENHOUSE_EMBED = (
    r"(?:job-)?boards\.greenhouse\.io/embed/job_(?:board(?:/js)?|app)"
    rf"\?(?:[^\s\"'<>?]{{0,300}}&)?for={_TOKEN}"
)
_BOARD_PATTERNS = (
    ("greenhouse", re.compile(_GREENHOUSE_EMBED)),
    ("greenhouse", re.compile(rf"(?:job-)?boards\.greenhouse\.io/{_TOKEN}")),
    ("lever", re.compile(rf"jobs\.(?:eu\.)?lever\.co/{_TOKEN}")),
    ("ashby", re.compile(rf"jobs\.ashbyhq\.com/{_TOKEN}")),
)  # fmt: skip
#: Path words that are part of a board's address but are not a company's board name.
_NOT_A_BOARD = frozenset({"embed", "v1", "api", "jobs", "job_board", "static", "assets"})
#: Systems we recognise but cannot read, by a mark in the page.
_UNSUPPORTED = (
    ("myworkdayjobs.com", "Workday"),
    ("ats.rippling.com", "Rippling"),
    ("apply.workable.com", "Workable"),
    ("icims.com", "iCIMS"),
    ("smartrecruiters.com", "SmartRecruiters"),
    ("taleo.net", "Taleo"),
    ("jobvite.com", "Jobvite"),
)


@dataclass(frozen=True)
class PageResult:
    """What one careers page said: a readable board, an unreadable system, or nothing."""

    board: BoardHit | None = None
    unsupported: str | None = None
    problem: str | None = None


def find_board_in_page(html: str) -> PageResult:
    """Look in `html` for an embedded board of a supported system, then for an unsupported one."""
    page = html.replace("\\/", "/").replace("&amp;", "&")  # as written inside scripts and links
    for kind, pattern in _BOARD_PATTERNS:
        for match in pattern.finditer(page):
            token = unquote(match.group(1)).rstrip(".")
            if _BOARD_NAME.fullmatch(token) and token.lower() not in _NOT_A_BOARD:
                region = "eu" if match[0].startswith(EU_HOST) else "us"
                return PageResult(board=BoardHit(kind, token, True, region))
    lowered = html.lower()
    for mark, name in _UNSUPPORTED:
        if mark in lowered:
            return PageResult(unsupported=name)
    return PageResult()


#: Where the boards themselves are.
BOARD_HOSTS = frozenset(
    ("boards.greenhouse.io", "job-boards.greenhouse.io", "jobs.lever.co", EU_HOST)
    + ("jobs.ashbyhq.com",)
)


def board_at(url: str) -> BoardHit | None:
    """Return the board an address is on, or None. The address says it, so nothing is requested."""
    if request_host(url) not in BOARD_HOSTS:
        return None
    return find_board_in_page(url).board


def resolve_host(host: str) -> list[str]:
    """Return the addresses a host name points to (empty when it does not resolve)."""
    try:
        return sorted({str(info[4][0]) for info in socket.getaddrinfo(host, 443)})
    except (OSError, UnicodeError):
        return []


def allowed_address(url: str) -> str | None:
    """Return why `url` may not be requested, or None when it may.

    https only; never LinkedIn or Handshake; never an IP address, `localhost`, or a name that
    points at a private, loopback, link-local, or otherwise non-public address (so a careers page
    cannot be used to reach this Mac or the local network). A trailing dot or odd spelling of an
    address does not get around it, because the name is resolved and its addresses are checked.
    """
    try:
        parts = urlsplit(url)
    except ValueError:  # such as "https://[abc"
        return "That is not a web address."
    host = request_host(url)
    if parts.scheme != "https" or not host:
        return "A careers page address must start with https://"
    if is_never_requested(url):
        return "Career Hub never requests LinkedIn or Handshake."
    local = "Use the company's web address, not an IP address or this machine."
    if host == "localhost" or host.endswith(".localhost"):
        return local
    try:
        ipaddress.ip_address(host)
        return local
    except ValueError:
        pass
    addresses = resolve_host(host)
    if not addresses:
        return "That address could not be found."
    for address in addresses:
        try:
            found = ipaddress.ip_address(address.split("%")[0])
            if not found.is_global or found.is_multicast:
                return local
        except ValueError:
            return local
    return None


#: The longest one page may take in all, in seconds, and the packings httpx can undo.
MAX_SECONDS = 60.0
_PACKINGS = ("gzip", "deflate", "br", "zstd")
#: What a request can end in. httpx reads a redirect's address too, and an odd one is no HTTPError.
_UNREACHABLE = (httpx.HTTPError, httpx.InvalidURL, UnicodeError)


def _read_capped(client: httpx.Client, url: str, limit: int) -> tuple[int, httpx.Headers, str]:
    """GET `url` and keep at most `limit` bytes of the body (the rest is never downloaded).

    The limit counts unpacked bytes, and a page packed twice can unpack one small piece into
    gigabytes, so the page is asked for unpacked and only a simple packing is read. The usual
    timeout is for each piece; `MAX_SECONDS` is for all of them (CH-365).
    """
    started = time.monotonic()
    with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as reply:
        named = reply.headers.get("content-encoding", "").lower().split(",")
        # A name httpx doesn't know, such as "utf-8", is a mistake of the site and unpacks nothing.
        packed = [name.strip() for name in named if name.strip() in _PACKINGS]
        if len(packed) > 1 or packed[:1] in (["br"], ["zstd"]):
            raise httpx.DecodingError("packed in a way that is not read")
        chunks: list[bytes] = []
        size = 0
        for chunk in reply.iter_bytes():
            chunks.append(chunk[: limit - size])
            size += len(chunk)
            if size >= limit:
                break
            if time.monotonic() - started > MAX_SECONDS:
                raise httpx.ReadTimeout("the page took too long")
        body = b"".join(chunks)
        try:
            text = body.decode(reply.encoding or "utf-8", errors="replace")
        except (LookupError, ValueError):  # a site may name an encoding that isn't one
            text = body.decode("utf-8", errors="replace")
        return reply.status_code, reply.headers, text


def _same_site_https(url: str, location: str) -> str | None:
    """Return the redirect target if it is https on the same site as `url`, else None."""
    try:
        target = str(httpx.URL(url).join(location))
    except (httpx.InvalidURL, ValueError):  # "javascript:...", or a host that can't be one
        return None
    here, there = urlsplit(url), urlsplit(target)
    # "acme.com" and "www.acme.com" are one site (CH-340); the caller checks a new name.
    same = there.netloc.removeprefix("www.") == here.netloc.removeprefix("www.")
    return target if there.scheme == "https" and same else None


def _new_host(url: str, moved: str) -> bool:
    """Say whether a redirect leads to another host name, whose address must be checked too."""
    return urlsplit(url).netloc != urlsplit(moved).netloc


def _load_robots(url: str, client: httpx.Client) -> Robots | str:
    """Return the site's parsed robots.txt, or the reason it could not be read."""
    parts = urlsplit(url)
    current = f"{parts.scheme}://{parts.netloc}/robots.txt"
    unreadable = "robots.txt could not be read, so the page was not fetched."
    for _ in range(MAX_REDIRECTS + 1):
        try:
            status, headers, text = _read_capped(client, current, MAX_ROBOTS_BYTES)
        except _UNREACHABLE:
            return unreadable
        if status in (301, 302, 303, 307, 308) and headers.get("location"):
            moved = _same_site_https(current, headers["location"])
            if moved is None or (_new_host(current, moved) and allowed_address(moved)):
                return unreadable
            current = moved
            continue
        if status >= 500:
            return unreadable
        if status >= 400:
            return Robots()  # no robots.txt: nothing is disallowed
        return parse_robots(text, PROGRAM)
    return unreadable


_ROBOTS_NO = "The site's robots.txt asks programs not to fetch that page, so it was not fetched."


def read_careers_page(url: str, client: httpx.Client) -> PageResult:
    """Fetch `url` once (after checking robots.txt) and look for a job board in it.

    Every address is checked first, and every redirect (same site, https only, at most three)
    is checked again against the address rules and robots.txt.
    """
    if own := board_at(url):  # it is the board, not a page that shows it (CH-357)
        return PageResult(board=own)
    why = allowed_address(url)
    if why:
        return PageResult(problem=why)
    robots = _load_robots(url, client)
    if isinstance(robots, str):
        return PageResult(problem=robots)
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        if not robots.allows(current):
            return PageResult(problem=_ROBOTS_NO)
        try:
            status, headers, text = _read_capped(client, current, MAX_BYTES)
        except _UNREACHABLE:
            return PageResult(problem="The careers page could not be reached.")
        if status in (301, 302, 303, 307, 308) and headers.get("location"):
            moved = _same_site_https(current, headers["location"])
            if moved is None:
                if own := board_at(headers["location"]):
                    return PageResult(board=own)
                return PageResult(
                    problem="The page redirected somewhere not allowed, so it was skipped."
                )
            if _new_host(current, moved):
                if why := allowed_address(moved):
                    return PageResult(problem=why)
                robots = _load_robots(moved, client)
                if isinstance(robots, str):
                    return PageResult(problem=robots)
            current = moved
            continue
        if status != 200:
            return PageResult(problem=f"The careers page answered with {status}.")
        return find_board_in_page(text)
    return PageResult(problem="The careers page redirected too many times.")


def new_client() -> httpx.Client:
    """Return the HTTP client used for careers pages (identifies itself, bounded waits)."""
    return httpx.Client(timeout=TIMEOUT_SECONDS, headers={"User-Agent": USER_AGENT})


def track_company(
    session: Session,
    targets: list[Target],
    name: str,
    careers_url: str | None = None,
    client: httpx.Client | None = None,
    aliases: Mapping[str, str] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> list[str]:
    """Follow `name` (adding it if new), look for its board, and return lines saying what happened.

    The name goes through the alias rules (`aliases`, CH-111), so "Old Name" follows "Name Now".
    """
    http = client or new_client()
    key = company_key(name, aliases)
    if not key:
        return ["That company name is empty."]
    target = next((t for t in targets if company_key(t.name, aliases) == key), None)
    lines = []
    if target is None:
        target = Target(name=" ".join(name.split()), enabled=True)
        targets.append(target)
        lines.append(f"Now following {target.name}.")
    else:
        target.enabled = True
        target.matched_on = None  # followed on purpose now, so "disable --matched-on" leaves it
        lines.append(f"{target.name} was already in your list; it is followed now.")
    if is_rejected(rejected_boards(session), target.name, target.board_kind, target.board):
        lines.append(f"You rejected its board {target.board!r}, so another one is looked for.")
        target.board_kind = target.board = None
    known = f"Its board is already known ({target.board_kind}:{target.board})."
    if target.board and not careers_url:
        return [*lines, known]
    if careers_url:
        result = read_careers_page(careers_url, http)
        if target.board:  # given on purpose: the company may have moved to another system (CH-368)
            old = (target.board_kind, target.board.casefold())
            if result.board is None or (result.board.kind, result.board.token.casefold()) == old:
                return [*lines, known]
            lines.append(
                f"Its old board ({target.board_kind}:{target.board}) stays until you press "
                "Stop using on System status."
            )
        if result.board:
            hit = result.board
            target.board_kind, target.board = hit.kind, hit.token  # type: ignore[assignment]
            target.unsupported_ats = None
            propose_source(
                session, hit.kind, target.name, hit.url, hit.config,
            )  # fmt: skip
            note = approval_note(session, hit.url)
            return [*lines, f"Found a {hit.kind} board {hit.token!r} on its careers page ({note})."]
        if result.unsupported:
            target.unsupported_ats = result.unsupported
            return [*lines, f"Board not supported: {result.unsupported}. You can still paste "
                    "single jobs with hub add-job."]  # fmt: skip
        lines.append(result.problem or "No supported job board was embedded in that page.")
        lines.append("Trying likely board names instead.")
    kwargs: dict[str, Any] = {"sleep": sleep} if sleep else {}
    others = [(t.board_kind, t.board) for t in targets if t is not target and t.board]
    report = find_boards(session, [target], http, taken=others, **kwargs)
    for _, hit in report.found:
        note = approval_note(session, hit.url)
        lines.append(f"Found a {hit.kind} board {hit.token!r} ({note}).")
    for _, hit in report.uncertain:
        lines.append(f"Unsure: a {hit.kind} board {hit.token!r} answered but does not name them.")
        lines.append(how_to_add(target.name, hit))
    if report.missed:
        lines.append("No board found. You can still paste single jobs with hub add-job.")
    if report.unanswered:
        lines.append("Some job boards didn't answer, so its board may be missed. Try again later.")
    if report.stopped:
        lines.append(report.stopped)
    return lines
