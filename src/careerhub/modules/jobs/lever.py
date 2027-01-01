"""Lever: the public postings feed of one company (`api.lever.co/v0/postings/<company>`).

Public data only, no key. `fetch_lever` returns the company's complete current listing as
`NormalizedJob`s; `ingest_lever` fetches and stores it, for an approved source only. Failures
behave as in `greenhouse.py`: a failed fetch raises `FetchError` and never closes postings.

The source's config is `{"board": "<company>"}`, and optionally `{"region": "eu"}` for companies on
Lever's European site (`api.eu.lever.co`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import httpx
from sqlalchemy.orm import Session

from careerhub.core.models import Job, Source
from careerhub.modules.jobs.greenhouse import board_token, html_to_text
from careerhub.modules.jobs.ingest import FetchError, ingest_source, read_listing, retryable_status
from careerhub.modules.jobs.places import join_places
from careerhub.modules.jobs.sources import require_approved
from careerhub.modules.jobs.store import IngestReport, NormalizedJob

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
KIND = "lever"
#: Where companies on Lever's European site show their jobs.
EU_HOST = "jobs.eu.lever.co"
API_BASES = {"us": "https://api.lever.co/v0/postings", "eu": "https://api.eu.lever.co/v0/postings"}
TIMEOUT_SECONDS = 30.0
_REGION = re.compile(r"^(us|eu)$")


def _text(value: object) -> str:
    """Return `value` if it is a string, else an empty string."""
    return value if isinstance(value, str) else ""


def description(posting: dict[str, Any]) -> str:
    """Join Lever's description, its titled lists (requirements and so on), and closing text."""
    parts = [_text(posting.get("descriptionPlain"))]
    for section in posting.get("lists") or []:
        if isinstance(section, dict):
            parts.append(_text(section.get("text")))
            parts.append(html_to_text(_text(section.get("content"))))
    parts.append(_text(posting.get("additionalPlain")))
    return "\n".join(part.strip() for part in parts if part.strip())


#: The kinds of employment to tell: a full-time job is what every other posting is.
NOT_FULL_TIME = re.compile(
    r"contract|freelance|temp|part.?time|intern(?!al)|co-?op|season|fixed|fellow|apprentic", re.I
)


def pay_range(currency: object, low: object, high: object, interval: str) -> str:
    """Write a pay range in full, also with one end: "Compensation: from USD 90000 per year"."""
    ends = [
        f"{end:.10g}"
        if isinstance(end, int | float) and not isinstance(end, bool) and 0 < end < 1e10
        else ""
        for end in (low, high)
    ]
    if not any(ends):
        return ""
    money = _text(currency) or "USD"
    amount = f"{money} {ends[0]} to {ends[1]}" if all(ends) else ""
    amount = amount or (f"from {money} {ends[0]}" if ends[0] else f"up to {money} {ends[1]}")
    return f"Compensation: {amount} {interval}".strip()


def pay_text(posting: dict[str, Any]) -> str:
    """Describe the pay, which Lever gives outside the description (`salaryRange`)."""
    lines = [_text(posting.get("salaryDescriptionPlain")).strip()]
    pay = posting.get("salaryRange")
    if isinstance(pay, dict):
        interval = _text(pay.get("interval")).replace("-", " ")
        lines.append(pay_range(pay.get("currency"), pay.get("min"), pay.get("max"), interval))
    return "\n".join(line for line in lines if line)


def normalize(posting: dict[str, Any], company_name: str) -> NormalizedJob:
    """Turn one Lever posting into a `NormalizedJob` (Lever gives no company name; use ours)."""
    categories = posting.get("categories") or {}
    offices: list[object] = []
    if isinstance(categories, dict):  # "location" is the first office, "allLocations" all of them
        every = categories.get("allLocations")
        offices = [categories.get("location"), *(every if isinstance(every, list) else [])]
    mode = _text(posting.get("workplaceType")).lower().replace("-", "")
    text = "\n".join(part for part in (description(posting), pay_text(posting)) if part)
    if mode in ("remote", "hybrid", "onsite"):  # the text often doesn't say (CH-295)
        text = f"{text}\nWorkplace: {mode}".strip()
    kind = _text(categories.get("commitment")) if isinstance(categories, dict) else ""
    if NOT_FULL_TIME.search(kind):  # the text often doesn't say (CH-343)
        text = f"{text}\nEmployment type: {kind}".strip()
    return NormalizedJob(
        company_name=company_name,
        external_id=str(posting["id"]),
        title=posting["text"],
        url=posting["hostedUrl"],
        location=join_places(offices, mode == "remote"),
        raw_text=text or None,
        raw_payload=posting,
    )


def fetch_lever(source: Source, client: httpx.Client | None = None) -> list[NormalizedJob]:
    """Fetch the complete listing for an approved Lever source."""
    require_approved(source)
    token = board_token(source)
    region = str(source.config.get("region", "us")).lower()
    if not _REGION.match(region):
        raise FetchError(f"Source {source.id} has an invalid 'region' (use us or eu).")
    http = client or httpx.Client(timeout=TIMEOUT_SECONDS)
    try:
        reply = http.get(f"{API_BASES[region]}/{token}", params={"mode": "json"})
    except httpx.HTTPError as error:
        raise FetchError(
            f"Lever request failed ({type(error).__name__}).", retryable=True
        ) from None
    if reply.status_code != 200:
        raise FetchError(
            f"Lever answered HTTP {reply.status_code} for {token!r}.",
            retryable=retryable_status(reply.status_code),
        )
    try:
        return read_listing(reply.json(), lambda record: normalize(record, source.name))
    except (ValueError, KeyError, TypeError, RecursionError):
        raise FetchError("Lever's reply had an unexpected shape.") from None


def job_is_gone(source: Source, job: Job, client: httpx.Client | None = None) -> bool | None:
    """Ask Lever about one posting: True if it says not found, False if it is still there.

    None means the check itself failed (an error or an unexpected status), which is not an answer.
    """
    if not _SAFE_ID.match(job.external_id):
        return None  # never put an odd id into a request path
    http = client or httpx.Client(timeout=TIMEOUT_SECONDS)
    region = str(source.config.get("region", "us")).lower()
    if region not in API_BASES:
        return None
    try:
        reply = http.get(f"{API_BASES[region]}/{board_token(source)}/{job.external_id}")
    except (httpx.HTTPError, FetchError):
        return None
    return {404: True, 200: False}.get(reply.status_code)


def ingest_lever(
    session: Session,
    source: Source,
    client: httpx.Client | None = None,
    aliases: Mapping[str, str] | None = None,
) -> IngestReport:
    """Fetch and store one approved Lever source, recording its health."""
    return ingest_source(
        session, source, fetch_lever, "Lever", client, check_gone=job_is_gone, aliases=aliases
    )
