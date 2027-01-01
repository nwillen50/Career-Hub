"""Ashby: the public job board of one company (`api.ashbyhq.com/posting-api/job-board/<board>`).

Public data only, no key. Same shape and rules as `greenhouse.py` and `lever.py`. The request asks
for compensation (`includeCompensation=true`); when a posting states a salary, a "Compensation"
line is added to the text so extraction and the salary filter can see it. Postings Ashby marks
unlisted (`isListed: false`) are left out. Ashby has no per-job address, so closures rely on the
nightly rules in `ingest.py`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import httpx
from sqlalchemy.orm import Session

from careerhub.core.models import Source
from careerhub.modules.jobs.filters import KNOWN_NAMES
from careerhub.modules.jobs.greenhouse import board_token, html_to_text
from careerhub.modules.jobs.ingest import FetchError, ingest_source, read_listing, retryable_status
from careerhub.modules.jobs.lever import NOT_FULL_TIME, pay_range
from careerhub.modules.jobs.places import city_country, join_places, parse_place, place_key
from careerhub.modules.jobs.sources import require_approved
from careerhub.modules.jobs.store import IngestReport, NormalizedJob

KIND = "ashby"
API_BASE = "https://api.ashbyhq.com/posting-api/job-board"
TIMEOUT_SECONDS = 30.0


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def compensation_line(posting: dict[str, Any]) -> str:
    """Describe a stated salary range, e.g. "Compensation: USD 120000 to 150000 per year"."""
    compensation = posting.get("compensation")
    components = compensation.get("summaryComponents") if isinstance(compensation, dict) else None
    for part in components or []:
        if not isinstance(part, dict) or part.get("compensationType") != "Salary":
            continue
        interval = _text(part.get("interval")).replace("1 ", "per ").lower()
        low, high = part.get("minValue"), part.get("maxValue")
        if any(end is not None and not isinstance(end, int | float) for end in (low, high)):
            continue
        if line := pay_range(part.get("currencyCode"), low, high, interval):
            return line
    return ""


def workplace(posting: dict[str, Any]) -> str:
    """Return "remote", "hybrid" or "onsite", or "" if the posting doesn't say.

    `workplaceType` is asked first: Ashby also sets `isRemote` on many hybrid jobs (CH-278).
    """
    stated = _text(posting.get("workplaceType")).lower().replace("-", "")
    if stated in ("remote", "hybrid", "onsite"):
        return stated
    return "remote" if posting.get("isRemote") is True else ""


def _city_of(office: dict[str, Any]) -> str | None:
    """Return "New York, NY" for an office that only has a name of its own ("Flatiron Office").

    Most names say the place, and then nothing is added: the text would change, and the posting
    would be read, and paid for, again (CH-368).
    """
    address = office.get("address")
    postal = address.get("postalAddress") if isinstance(address, dict) else None
    if not isinstance(postal, dict):
        return None
    name, city = _text(office.get("location")).strip(), _text(postal.get("addressLocality")).strip()
    place = parse_place(name)
    bare = re.sub(r"\b(?:office|hq|headquarters|campus)\b", " ", place_key(name)).strip()
    says_where = place.country or place.region or place.remote
    if not city or not name or says_where or city_country(bare) or bare in KNOWN_NAMES:
        return None
    if place_key(city) in place_key(name):
        return None
    return ", ".join(filter(None, (city, _text(postal.get("addressRegion")).strip())))


def normalize(posting: dict[str, Any], company_name: str) -> NormalizedJob:
    """Turn one Ashby posting into a `NormalizedJob`."""
    body = _text(posting.get("descriptionPlain")) or html_to_text(
        _text(posting.get("descriptionHtml"))
    )
    lines = [body.strip(), compensation_line(posting)]
    mode = workplace(posting)
    if mode:
        lines.append(f"Workplace: {mode}")
    if NOT_FULL_TIME.search(kind := _text(posting.get("employmentType"))):
        lines.append(f"Employment type: {kind}")
    text = "\n".join(line for line in lines if line)
    others = posting.get("secondaryLocations")
    offices = [posting.get("location"), _city_of(posting)]
    for office in others if isinstance(others, list) else []:
        if isinstance(office, dict):
            offices += [office.get("location"), _city_of(office)]
    return NormalizedJob(
        company_name=company_name,
        external_id=str(posting["id"]),
        title=posting["title"],
        url=posting["jobUrl"],
        location=join_places(offices, mode == "remote"),
        raw_text=text or None,
        raw_payload=posting,
    )


def fetch_ashby(source: Source, client: httpx.Client | None = None) -> list[NormalizedJob]:
    """Fetch the complete listing for an approved Ashby source."""
    require_approved(source)
    token = board_token(source)
    http = client or httpx.Client(timeout=TIMEOUT_SECONDS)
    try:
        reply = http.get(f"{API_BASE}/{token}", params={"includeCompensation": "true"})
    except httpx.HTTPError as error:
        raise FetchError(
            f"Ashby request failed ({type(error).__name__}).", retryable=True
        ) from None
    if reply.status_code != 200:
        raise FetchError(
            f"Ashby answered HTTP {reply.status_code} for board {token!r}.",
            retryable=retryable_status(reply.status_code),
        )
    try:
        listed = [
            record
            for record in reply.json()["jobs"]
            if not isinstance(record, dict) or record.get("isListed", True)
        ]
        return read_listing(listed, lambda record: normalize(record, source.name))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise FetchError("Ashby's reply had an unexpected shape.") from None


def ingest_ashby(
    session: Session,
    source: Source,
    client: httpx.Client | None = None,
    aliases: Mapping[str, str] | None = None,
) -> IngestReport:
    """Fetch and store one approved Ashby source, recording its health."""
    return ingest_source(session, source, fetch_ashby, "Ashby", client, aliases=aliases)
