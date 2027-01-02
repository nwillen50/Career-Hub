"""Add a job by pasting its link (`hub add-job <url>`), CH-96.

Three paths, in this order:

1. **A Greenhouse, Lever, or Ashby posting address**: fetched through that system's public API.
2. **Any other site (LinkedIn, Handshake, ...)**: the page is *never* fetched or scraped, and no
   code here may request a site on the list in `never.py`. The user gives the company and title
   (or they are read from the link's own text); if the job is already known, or is on a company
   board we have an approved source for, that copy is used.
3. **Otherwise**: the user pastes the description; the job is stored with the original link.

Manual jobs belong to the source `manual`, whose listings never close a job (ADR-0011): the user
closes them, or a company feed that later lists the same job takes over through the usual dedupe.
Nothing here applies to a job or sends anything.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.orm import Session

from careerhub.core.companies import company_by_key, names_of
from careerhub.core.models import Job, Source
from careerhub.core.names import company_key
from careerhub.modules.jobs import ashby, greenhouse, lever
from careerhub.modules.jobs.adapters import ADAPTERS
from careerhub.modules.jobs.filters import is_in
from careerhub.modules.jobs.ingest import FetchError, clean_posting
from careerhub.modules.jobs.never import is_never_requested
from careerhub.modules.jobs.places import parse_places, place_key, state_code
from careerhub.modules.jobs.store import (
    NormalizedJob,
    first_place,
    squash,
    stopped_sources,
    store_jobs,
)
from careerhub.modules.jobs.targets import TargetsError, load_targets
from careerhub.profile.contact_names import (
    People,
    is_unlike_a_word,
    remove_people,
    without_contacts,
)
from careerhub.profile.files import load_profile_doc
from careerhub.profile.redact import (
    normalize,
    redact_emails_and_phones,
    redact_own_numbers,
    redact_profile_links,
    remove_name,
    remove_usernames,
)

MANUAL_URL = "manual://added-by-you"
TIMEOUT_SECONDS = 30.0
#: How much of a pasted page is read to find its city, which is written near the top.
MAX_PLACE_TEXT = 1500
_ID = re.compile(r"^[A-Za-z0-9_-]+$")
#: A site name has at least one dot, like "example.com" (any alphabet).
_HOST = re.compile(r"^[\w-]+(\.[\w-]+)+\.?$")
_SLUG = re.compile(r"/([a-z0-9-]+?)-at-([a-z0-9-]+?)-\d{4,}(?:/|\?|$)", re.IGNORECASE)
#: What a pasted job keeps instead of a board's record.
PASTED = {"added": "manual"}


class ManualJobError(Exception):
    """The job couldn't be added; the message says what the user can do (no page content).

    `field` names the box of the web form that has to change: url, company, title or text (CH-362).
    """

    def __init__(self, message: str, field: str = "url") -> None:
        """Keep the message and the box it is about."""
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class PostingRef:
    """A posting on a system with a public API."""

    kind: str
    board: str
    posting_id: str
    #: Lever keeps some companies on a European site of its own.
    region: str = "us"


@dataclass(frozen=True)
class AddResult:
    """How the job was added."""

    job: Job
    how: str
    #: True when the job was in the list before, so nothing new was saved.
    listed: bool = False


def with_scheme(url: str) -> str:
    """Return `url` with https:// added if it has no scheme ("linkedin.com/jobs/view/1").

    Raises `ManualJobError` for text that can't be a web address, such as "not a link".
    """
    url = url.strip()
    url = url if re.match(r"[a-z][a-z0-9+.-]*://", url, re.I) else "https://" + url
    try:
        parsed = urlparse(url)
        good = parsed.scheme in ("http", "https") and _HOST.match(parsed.hostname or "")
    except ValueError:
        good = None
    if not good or re.search(r"\s", url):
        raise ManualJobError("That is not a web address. Copy it from your browser.")
    return url


def classify(url: str) -> PostingRef | None:
    """Recognize a Greenhouse, Lever, or Ashby posting address (no request is made)."""
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    parts = [p for p in parsed.path.split("/") if p]
    region = "us"
    if parsed.scheme not in ("http", "https") or is_never_requested(url):
        return None
    greenhouse_host = host in ("boards.greenhouse.io", "job-boards.greenhouse.io")
    if greenhouse_host and parts == ["embed", "job_app"]:  # inside a company's own page
        query = parse_qs(parsed.query)
        board, posting_id = (query.get(name, [""])[0] for name in ("for", "token"))
        ok, kind = True, "greenhouse"
    elif greenhouse_host and len(parts) >= 3:
        board, marker, posting_id = parts[0], parts[1], parts[2]
        ok = marker == "jobs"
        kind = "greenhouse"
    elif host in ("jobs.lever.co", lever.EU_HOST) and len(parts) >= 2:
        board, posting_id, ok, kind = parts[0], parts[1], True, "lever"
        region = "eu" if host == lever.EU_HOST else "us"
    elif host == "jobs.ashbyhq.com" and len(parts) >= 2:
        board, posting_id, ok, kind = parts[0], parts[1], True, "ashby"
    else:
        return None
    if not (ok and _ID.match(board) and _ID.match(posting_id)):
        return None
    return PostingRef(kind, board, posting_id, region)


def guess_from_link(url: str) -> tuple[str, str] | None:
    """Read (title, company) from a link's own text, like `.../software-engineer-at-acme-12345`.

    Only the text of the address is read; the page is not requested. Returns None if it doesn't fit.
    """
    try:
        path = unquote(urlparse(url.strip()).path)
    except ValueError:  # such as "https://[abc"
        return None
    match = _SLUG.search(path)
    if not match:
        return None
    return match.group(1).replace("-", " ").title(), match.group(2).replace("-", " ").title()


def _get(http: httpx.Client, url: str, params: dict[str, str] | None = None) -> httpx.Response:
    """Make one public API request (never to a site on the never-request list)."""
    if is_never_requested(url):
        raise ManualJobError("That site is never requested by Career Hub.")
    try:
        reply = http.get(url, params=params)
    except httpx.HTTPError:
        raise ManualJobError(
            "The job board could not be reached, so nothing was added. Check your internet "
            "connection and try again."
        ) from None
    if reply.status_code != 200:
        raise ManualJobError(f"The job board answered HTTP {reply.status_code}.")
    return reply


def fetch_posting(
    ref: PostingRef, company: str | None, client: httpx.Client | None
) -> NormalizedJob:
    """Fetch one posting through its system's public API."""
    http = client or httpx.Client(timeout=TIMEOUT_SECONDS)
    name = company or ref.board.replace("-", " ").title()
    try:
        if ref.kind == "greenhouse":
            record = _get(http, f"{greenhouse.API_BASE}/{ref.board}/jobs/{ref.posting_id}").json()
            return greenhouse.normalize(record, name)
        if ref.kind == "lever":
            base = lever.API_BASES[ref.region]
            return lever.normalize(_get(http, f"{base}/{ref.board}/{ref.posting_id}").json(), name)
        reply = _get(http, f"{ashby.API_BASE}/{ref.board}", {"includeCompensation": "true"})
        for record in reply.json()["jobs"]:
            if str(record.get("id")) == ref.posting_id and record.get("isListed", True):
                return ashby.normalize(record, name)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ManualJobError("The job board's reply had an unexpected shape.") from None
    raise ManualJobError("That posting was not found on the company's board (it may be closed).")


def manual_source(session: Session) -> Source:
    """Return the `manual` source, creating it (approved: adding a job is the user's own act)."""
    source = session.scalars(select(Source).where(Source.url == MANUAL_URL)).first()
    if source is None:
        source = Source(kind="manual", name="Added by you", url=MANUAL_URL, status="approved")
        session.add(source)
        session.commit()
    return source


def _listed() -> ColumnElement[bool]:
    """Return the condition for a job the user can still see.

    One from a source they stopped using is hidden (CH-261), so its link can be added again.
    """
    return and_(Job.status != "closed", Job.source_id.not_in(stopped_sources()))


def _position_of(city: str, text: str) -> int | None:
    """Return where `text` first names `city`, however it is spelled ("St. Louis")."""
    key = place_key(city)
    named = re.compile(rf"{re.escape(key)}(?!\w)")
    for word in re.finditer(r"(?<!\w)\w", text):
        if named.match(place_key(text[word.start() : word.start() + len(city) + 20])):
            return word.start()
    return None


#: "Denver, CO" in a pasted page.
_CITY_STATE = re.compile(r"([A-Z][\w.' -]{2,30}), ([A-Z]{2})\b")
#: Parts of a link that say where it was clicked, and nothing about the job.
_TRACKING = re.compile(r"(?:utm_\w+|gh_src|lever-(?:source|origin)\w*|fbclid|gclid)", re.IGNORECASE)


#: "#job-102" and "#48213" are jobs on a page that lists several; "#section-2" is a place on one.
_JOB_ANCHOR = re.compile(
    r"^(?!:~:)(?=.*\d)(?:.*(?:job|position|role|opening|vacanc|posting|req)|\W*\d{3,}$)",
    re.IGNORECASE,
)


#: The same on LinkedIn, whose links are never the same twice.
_LINKEDIN_TRACKING = re.compile(r"(?:refId|trackingId|trk\w*|eBP|lipi|originalSubdomain)", re.I)
_LINKEDIN = re.compile(r"https?://(?:[\w-]+\.)?linkedin\.com/", re.I)


def _without_tracking(url: str) -> str:
    """Return `url` without its tracking parts, to compare two links to one page.

    "#apply" is a place on the page, but "#/job/101" is a page of its own, and "#job-102" is one of
    the jobs on it (CH-357).
    """
    link, _, place = url.partition("#")
    address, _, query = link.partition("?")
    clicked = [_TRACKING, *([_LINKEDIN_TRACKING] if _LINKEDIN.match(url) else [])]
    kept = [
        part
        for part in query.split("&")
        if part and not any(known.fullmatch(part.split("=")[0]) for known in clicked)
    ]
    numbered = _JOB_ANCHOR.search(place)
    page = f"#{place}" if place.startswith(("/", "!")) or numbered else ""
    return "?".join((address.rstrip("/"), "&".join(kept))) + page


def _shown_as(session: Session, job: Job) -> Job:
    """Return the posting that stands for `job` in the lists: the one it is a copy of, if open."""
    original = session.get(Job, job.duplicate_of_id) if job.duplicate_of_id else None
    if original is None or original.source_id == job.source_id:
        return job
    listed = session.scalar(select(Job.id).where(Job.id == original.id, _listed()))
    return original if listed else job


def _named_first(jobs: list[Job], text: str, company: str) -> Job | None:
    """Return the job whose city a pasted page names first, or None if another city comes before.

    A page names the job's city near the top and the company's other offices further down. The
    company's own name is left out: "Boston Scientific" is not a place.
    """
    top = re.sub(re.escape(company.strip()), lambda m: " " * len(m[0]), text, flags=re.IGNORECASE)
    top = top[:MAX_PLACE_TEXT]
    found: list[tuple[int, int, Job]] = []
    for order, job in enumerate(jobs):
        for place in parse_places([job.location or ""]):
            start = _position_of(place.city, top) if place.city else None
            if start is not None:
                found.append((start, order, job))
    if not found:
        return None
    start, _, job = min(found, key=lambda one: one[:2])
    for other in _CITY_STATE.finditer(top[:start]):
        if state_code(other[2]):
            return None  # "Denver, CO. Our headquarters are in Austin."
    return job


def _is_elsewhere(jobs: list[Job], text: str, company: str) -> bool:
    """Say whether the first "City, ST" of a pasted page is another city than that of `jobs`.

    Cities are compared as the filters do, so "New York City" is "New York, NY".
    """
    offices = [place for job in jobs for place in parse_places([job.location or ""])]
    if not any(place.city for place in offices) or _named_first(jobs, text, company) is not None:
        return False
    top = (
        found[0] for found in _CITY_STATE.finditer(text[:MAX_PLACE_TEXT]) if state_code(found[2])
    )
    named = next(top, None)
    return named is not None and not any(is_in(place, named, ()) for place in offices)


def find_known(
    session: Session,
    company: str,
    title: str,
    aliases: Mapping[str, str] | None = None,
    text: str | None = None,
) -> Job | None:
    """Return a stored, open job at `company` with this title (ignoring case and punctuation).

    `company` may be the old name of one that was merged into another. When the title is open in
    several cities, it is the one whose city the pasted `text` names; if that doesn't tell, None.
    Without text to store instead, `ManualJobError` says which ones there are (CH-315).
    """
    employer = company_by_key(session, company_key(company, aliases))
    if employer is None:
        return None
    rows = session.scalars(
        select(Job).where(Job.company_id == employer.id, _listed()).order_by(Job.id)
    )
    same = [job for job in rows if squash(job.title) == squash(title)]
    ids = {job.id for job in same}
    same = [job for job in same if job.duplicate_of_id not in ids]  # one job at two sources
    places = {place for job in same if (place := first_place(job.location))}
    if len(places) < 2:
        if same and text and _is_elsewhere(same, text, company):
            return None  # an opening in another city than the one in the list (CH-340)
        return same[0] if same else None
    if text and text.strip():
        return _named_first(same, text, company)
    listed = "; ".join(sorted({job.location or "no place" for job in same})[:5])
    raise ManualJobError(
        f"{same[0].company.name} has several open jobs with that title ({listed}), and they are "
        "already in your list. To add yours as well, paste its description.",
        "text",
    )


def find_by_link(session: Session, url: str) -> Job | None:
    """Return a stored, open job with this link, whatever tracking either of them carries."""
    wanted, address = _without_tracking(url), url.partition("#")[0].partition("?")[0].rstrip("/")
    rows = session.scalars(
        select(Job)
        .where(Job.url.startswith(address, autoescape=True), _listed())
        .order_by(Job.url != url, Job.id)
    )
    found = next((job for job in rows if _without_tracking(job.url or "") == wanted), None)
    found = found or _by_board_id(session, url)
    return _shown_as(session, found) if found else None


def _by_board_id(session: Session, url: str) -> Job | None:
    """Return the listed job whose number a company's own page has in its link (CH-368).

    "acme.com/careers?gh_jid=7512345" is Greenhouse's job 7512345, whatever else the link holds.
    Those numbers are never given twice, so no request and no company name is needed.
    """
    try:
        parsed = urlparse(url.strip())
        query = parse_qs(parsed.query)
    except ValueError:
        return None
    named = [("greenhouse", query.get("gh_jid")), ("ashby", query.get("ashby_jid"))]
    if (parsed.hostname or "").lower().endswith("greenhouse.io"):
        named.append(("greenhouse", query.get("token")))
    for kind, values in named:
        if values and _ID.match(values[0]):
            found = session.scalars(
                select(Job)
                .join(Source, Source.id == Job.source_id)
                .where(Source.kind == kind, Job.external_id == values[0], _listed())
                .order_by(Job.id)
            ).first()
            if found is not None:
                return found
    return None


def find_posting(session: Session, ref: PostingRef) -> Job | None:
    """Return the stored, open job for a public board posting, from its feed or added by link."""
    rows = session.execute(
        select(Job, Source)
        .join(Source, Source.id == Job.source_id)
        .where(Job.external_id == ref.posting_id, _listed())
        .order_by(Job.id)
    )
    for job, source in rows:
        board = str((source.config or {}).get("board", "")).lower()
        if source.url == MANUAL_URL or (source.kind == ref.kind and board == ref.board.lower()):
            return _shown_as(session, job)
    return None


def _name_of_board(session: Session, ref: PostingRef) -> str | None:
    """Return the company whose job board this is, if it is one of the user's sources or targets.

    Lever and Ashby don't say whose board it is, and a guess from the address ("Acmerobotics") would
    be a second company beside the real one (CH-280).
    """
    board = ref.board.lower()
    for source in session.scalars(
        select(Source).where(Source.kind == ref.kind).order_by(Source.id)
    ):
        if str((source.config or {}).get("board", "")).lower() == board:
            return source.name
    try:
        targets = load_targets()
    except TargetsError:
        return None
    return next(
        (t.name for t in targets if t.board_kind == ref.kind and (t.board or "").lower() == board),
        None,
    )


def _from_company_board(
    session: Session,
    company: str,
    title: str,
    client: httpx.Client | None,
    aliases: Mapping[str, str] | None = None,
    text: str | None = None,
) -> Job | None:
    """Refresh the company's own approved board sources, then look for the job again."""
    wanted = company_key(company, aliases)
    employer = company_by_key(session, wanted)
    names = names_of(employer) if employer is not None else {wanted}
    for source in session.scalars(select(Source).where(Source.status == "approved")):
        if source.kind in ADAPTERS and company_key(source.name, aliases) in names:
            try:
                ADAPTERS[source.kind](session, source, client, aliases=aliases)
            except FetchError:
                continue
            found = find_known(session, company, title, aliases, text)
            if found is not None:
                return found
    return None


def _store(session: Session, item: NormalizedJob, aliases: Mapping[str, str] | None = None) -> Job:
    try:
        item = clean_posting(item)
    except TypeError:
        raise ManualJobError("The job board gave no title or address for that posting.") from None
    store_jobs(session, manual_source(session), [item], close_missing=False, aliases=aliases)
    job = session.scalars(
        select(Job).where(
            Job.source_id == manual_source(session).id, Job.external_id == item.external_id
        )
    ).one()
    return job


def without_people(session: Session, text: str) -> str:
    """Remove what a pasted page says about you and your contacts.

    That is your name and usernames, birth date and ID numbers, their names, and any email, phone or
    LinkedIn profile.
    LinkedIn and Handshake print them for someone signed in ("People you know"), and a posting may
    go to a model that trains on what it reads.
    """
    text = redact_own_numbers(redact_profile_links(redact_emails_and_phones(text)))
    doc = load_profile_doc()
    if doc is not None and doc.name.strip():
        given = doc.name.replace(",", " ").split()
        others = [f"{alias} {given[-1]}" for alias in doc.aliases if alias.isalpha()]
        whole = [a for a in doc.aliases if " " in a.strip()]
        text = remove_people(text, People.named([doc.name, *others, *whole]), "[name]", False)
        for handle in (n for n in (doc.name, *doc.aliases) if is_unlike_a_word(n)):
            text = remove_name(text, handle)
        text = remove_usernames(text, doc.name, doc.aliases)
    return without_contacts(session, text, firsts=False)


def clean_pasted_again(session: Session) -> int:
    """Remove people from pasted pages who weren't known when the page was added (CH-319).

    Contacts are often imported, and a name filled in, after the first jobs are pasted. Returns how
    many postings changed; those are read once more.
    """
    query = select(Job).where(Job.source_id == manual_source(session).id, Job.status != "closed")
    changed = 0
    for job in session.scalars(query):
        if job.raw_payload != PASTED or not job.raw_text:
            continue  # a public posting from the company's board
        cleaned, title = without_people(session, job.raw_text), without_people(session, job.title)
        if title == normalize(job.title):  # only its dash: no reason to read it again
            title = job.title
        if (cleaned, title) != (job.raw_text, job.title):
            job.raw_text, job.title = cleaned, title
            changed += 1
    session.commit()
    return changed


#: A line that begins the list of other jobs on a copied page.
_OTHER_JOBS = re.compile(
    r"^[ \t]*(?:(?:more|similar|related|recommended|other)[ \t]+(?:jobs|roles|openings)"
    r"(?:[ \t]*\(\d+\)|[ \t]+(?:for you|like this|you may like|at [^\n]{2,40}))?"
    r"|jobs (?:you may (?:like|be interested in)|similar to this|for you)|people also viewed"
    r"|similar searches)[ \t]*:?[ \t]*$",
    re.I | re.M,
)
#: A heading of a description, with at least a line of text under it.
_DESCRIBED = re.compile(
    r"^[ \t]*(?:about (?:the|this) (?:job|role|position|opportunity)"
    r"|(?:full )?job (?:description|summary)|(?:key )?responsibilities|overview|the role"
    r"|(?:basic |minimum |required )?(?:qualifications|requirements)|(?:role|position) summary"
    r"|what you(?:['\u2019]ll| will) do)[ \t]*:?[ \t]*\n\s*\S[^\n]{14,}",
    re.I | re.M,
)
#: So much text behind the title is the description, whatever its headings.
_LONG_ENOUGH = 600


def _own_posting(text: str, title: str) -> str:
    """Cut the other jobs off a copied page: their pay and places were read as this one's (CH-386).

    Only once this job's title and its description have passed. Without a sign of the description,
    all is kept: too much text costs less than none.
    """
    for found in _OTHER_JOBS.finditer(text):
        before, after = text[: found.start()], text[found.end() :]
        named = before.casefold().find(title.strip().casefold())
        if named < 0:
            continue
        own = before[named:]
        if _DESCRIBED.search(own) or (len(own) > _LONG_ENOUGH and not _DESCRIBED.search(after)):
            return before.rstrip()
    return text


def add_job(
    session: Session,
    url: str,
    company: str | None = None,
    title: str | None = None,
    text: str | None = None,
    client: httpx.Client | None = None,
    aliases: Mapping[str, str] | None = None,
) -> AddResult:
    """Add the job at `url` by the first path that works. Raises `ManualJobError` if none does.

    `aliases` are the user's company aliases (already resolved), so a link pasted under an old
    company name joins the company's current one (CH-130).
    """
    if text and title:
        text = _own_posting(text, title)
    ref = classify(url)
    if ref is not None:
        saved = find_posting(session, ref) or find_by_link(session, url)
        if saved is not None:
            return AddResult(saved, "already in your list", listed=True)
        try:
            item = fetch_posting(ref, company or _name_of_board(session, ref), client)
            return AddResult(_store(session, item, aliases), f"fetched from {ref.kind}")
        except ManualJobError:
            if not (text and text.strip() and company and title):
                raise  # a closed posting can still be added from pasted text
    # What you typed may hold a name too: "ML Engineer (Priya Raman's team)" (CH-374).
    shown = without_people(session, title) if title else None
    linked = find_by_link(session, url)
    if linked is not None and not (company and title):
        return AddResult(linked, "already in your list", listed=True)
    if (
        linked is not None
        and company
        and title
        and squash(linked.title)
        in (
            squash(title),
            squash(shown or title),
        )
    ):
        if linked.company.name_key == company_key(company, aliases):
            return AddResult(linked, "already in your list", listed=True)
    if company and title:
        known = (
            find_known(session, company, title, aliases, text)
            or find_known(session, company, shown or title, aliases, text)
            or _from_company_board(session, company, title, client, aliases, text)
        )
        if known is not None:
            manual = known.source_id == manual_source(session).id
            origin = "" if manual else " from the company's own board"
            return AddResult(known, "already in your list" + origin, listed=True)
        if linked is not None:  # adding it would list one job twice; replacing it could lose one
            raise ManualJobError(
                f'That link is already in your list, as "{linked.title}" at {linked.company.name}. '
                "If this is a different job, use its own link."
            )
    if text and text.strip() and company and title:
        digest = hashlib.sha256(f"{url}|{company}|{title}".encode()).hexdigest()[:16]
        pasted = without_people(session, text.strip())
        item = NormalizedJob(company, digest, shown or title, url, None, pasted, PASTED)
        return AddResult(_store(session, item, aliases), "stored from the text you pasted")
    missing = [
        n for n, v in (("company", company), ("title", title), ("description text", text)) if not v
    ]
    raise ManualJobError(
        "Not found on a company board. To add it, give " + ", ".join(missing) + "."
        if missing
        else "The job could not be added.",
        missing[0].split()[-1] if missing else "url",
    )


def set_manual_job_closed(session: Session, job_id: int, closed: bool) -> Job:
    """Close (or reopen) a job the user added by link, and return it. Never deletes anything.

    Career Hub's own feeds never close these (ADR-0011), so this is the only way. Jobs that came
    from a company feed are refused: the feed closes them when they disappear.
    """
    job = session.get(Job, job_id)
    if job is None:
        raise ManualJobError(f"No job numbered {job_id}.")
    if job.source_id != manual_source(session).id:
        raise ManualJobError(
            f"Job {job_id} was not added by link; its company feed closes it when it disappears."
        )
    job.status = "closed" if closed else "new"
    session.commit()
    return job
