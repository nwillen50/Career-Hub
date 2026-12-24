"""Understand a posting: turn its text into structured fields with a model (build step 5).

The prompt is the versioned file `prompts/extract_job_v1.md`. The model's answer is checked
against `JobFields` by `complete_validated` (retry once, then escalate), so a prompt-injected
posting can at worst skew these fields, not produce anything else. Postings are public data, so
calls are tier PUBLIC and may use any provider. Results are saved in `Job.structured_fields`
with the prompt version, and a posting already extracted with this version is skipped.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from careerhub.core.models import Job, utcnow
from careerhub.llm import LLMRequest, PrivacyTier, Router
from careerhub.llm.validated import complete_validated
from careerhub.prompts import load_prompt, render

PROMPT_NAME = "extract_job"
PROMPT_VERSION = 3
#: Postings are cut to this many characters before they reach the model, to bound cost.
MAX_POSTING_CHARS = 12_000

Level = Literal["internship", "new_grad", "entry", "mid", "senior", "staff_plus", "unknown"]
Remote = Literal["remote", "hybrid", "onsite", "unknown"]
Visa = Literal["yes", "no", "unknown"]
Degree = Literal["none", "associate", "bachelor", "master", "phd", "unknown"]
WorkAuth = Literal[
    "none_stated",
    "us_citizen_required",
    "clearance_required",
    "local_right_to_work_required",
    "unknown",
]


_DATES = ("deadline", "graduation_earliest", "graduation_latest", "start_date")
#: Whole-number fields and the largest value that makes sense.
_NUMBERS = {"years_experience_min": 40, "salary_min_usd": None, "salary_max_usd": None}
_LARGEST = 10**12
_LISTS = {"locations": None, "required_skills": 10, "degree_fields": 10, "preferred_skills": 10}
#: "$85,000" or "85000.50". A comma counts only between thousands: "1,5" is not 15.
_AMOUNT = re.compile(r"\$?\s*((?:\d{1,3}(?:,\d{3})+|\d{1,12})(?:\.\d+)?)")
#: A whole date, with or without a time. "2026-12-01 to 2027-06-30" is two dates, not the first.
_DAY = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[T ]\d{2}:\S*)?")
#: Words a model writes in a list when the posting didn't say.
_NOT_STATED = frozenset(
    ("unknown", "n/a", "na", "none", "null", "not stated", "not specified", "not listed", "-")
)


def _whole(value: object, most: int | None) -> int | None:
    """Return a stated number as a whole one ("$85,000", 85000.5), or None if it can't be."""
    if isinstance(value, str) and (match := _AMOUNT.fullmatch(value.strip())):
        value = float(match[1].replace(",", ""))
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return int(value) if 0 <= value <= (most or _LARGEST) else None


def _date(name: str, value: object) -> str | None:
    """Return a stated date as ISO text, or None if there is no such day.

    A month alone ("2027-05") is enough for a graduation or start date, never for a deadline.
    """
    text = str(value).strip()
    if name != "deadline" and re.fullmatch(r"\d{4}-\d{2}", text):
        text += "-01"
    match = _DAY.fullmatch(text)
    try:
        return date.fromisoformat(match[1]).isoformat() if match else None
    except ValueError:
        return None


def _repaired(answer: dict[Any, Any]) -> dict[Any, Any]:
    """Return a model's answer with its odd optional values fixed, or dropped to "unknown"."""
    fixed = dict(answer)
    for name in _DATES:
        if fixed.get(name) is not None:
            fixed[name] = _date(name, fixed[name])
    for name, most in _NUMBERS.items():
        if fixed.get(name) is not None:
            fixed[name] = _whole(fixed[name], most)
    for name, length in _LISTS.items():
        items = fixed.get(name, [])
        if isinstance(items, str):
            items = [items]
        if items is None or isinstance(items, list):
            stated = [i for i in items or [] if isinstance(i, str) and i.strip()]
            fixed[name] = [i for i in stated if i.strip().lower() not in _NOT_STATED][:length]
    # A null choice ("level": null) means the posting didn't say: leave it to the default.
    return {k: v for k, v in fixed.items() if v is not None}


class JobFields(BaseModel):
    """What the model must say about a posting. Unknown facts are `unknown`, null, or empty."""

    model_config = ConfigDict(extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def _repair_small_flaws(cls, answer: object) -> object:
        """Fix or drop an odd optional value, so one of them never loses the whole job (CH-230).

        Only small flaws: a choice that is not on the list or an endless summary is still an error,
        so the model is asked again.
        """
        return _repaired(answer) if isinstance(answer, dict) else answer

    level: Level = "unknown"
    locations: list[str] = Field(default_factory=list)
    remote: Remote = "unknown"
    visa_sponsorship: Visa = "unknown"
    deadline: date | None = None
    years_experience_min: int | None = Field(default=None, ge=0, le=40)
    salary_min_usd: int | None = Field(default=None, ge=0)
    salary_max_usd: int | None = Field(default=None, ge=0)
    required_skills: list[str] = Field(default_factory=list, max_length=10)
    #: Eligibility facts (CH-98). Unknown stays "unknown"; nothing is guessed.
    degree_required: Degree = "unknown"
    degree_preferred: Degree = "unknown"
    degree_fields: list[str] = Field(default_factory=list, max_length=10)
    equivalent_experience_ok: Visa = "unknown"
    #: The graduation dates a posting targets (for example a class of 2027), if it says.
    graduation_earliest: date | None = None
    graduation_latest: date | None = None
    work_authorization: WorkAuth = "unknown"
    start_date: date | None = None
    #: Skills the posting calls preferred or nice to have. They never lower a score.
    preferred_skills: list[str] = Field(default_factory=list, max_length=10)
    #: Two or three plain sentences on what the job is, written only from the posting.
    summary: str | None = Field(default=None, max_length=800)
    #: A short label such as "applied ML, computer vision".
    role_focus: str | None = Field(default=None, max_length=120)


#: A deadline this long before Career Hub first saw the posting can't be that posting's.
_LONG_PAST = timedelta(days=180)


def _states_day(text: str, day: date) -> bool:
    """Say whether `text` has this day with its year ("Feb. 1, 2027", "1 February 2027")."""
    month, number = rf"{day:%b}\w*\.?", rf"0?{day.day}(?:st|nd|rd|th)?"
    forms = (
        rf"{month}\s+{number},?\s+{day.year}",
        rf"{number}\s+(?:of\s+)?{month},?\s+{day.year}",
        rf"{day.isoformat()}",
        rf"0?{day.month}/0?{day.day}/(?:{day.year}|{day:%y})",
    )
    return re.search(rf"\b(?:{'|'.join(forms)})\b", text, re.I) is not None


def _deadline_year(job: Job, deadline: date | None) -> date | None:
    """Return the deadline in the right year when the posting gives none (CH-296).

    "Apply by February 1" leaves the year to the model, which doesn't know today's date. Read as
    last year's, it would send a good job to the end of every list. The first such day after the
    posting date is meant. A year that the posting does state is believed.
    """
    if deadline is None or _states_day(job.raw_text or "", deadline):
        return deadline
    earliest = job.posted_on or (job.first_seen_at.date() - _LONG_PAST)
    try:
        while deadline < earliest:
            deadline = deadline.replace(year=deadline.year + 1)
    except ValueError:  # February 29
        return None
    return deadline


def posting_hash(job: Job) -> str:
    """Hash the posting as the model sees it, so changed text means re-extraction."""
    material = "\n".join([job.title, job.location or "", job.raw_text or ""])
    return hashlib.sha256(material.encode()).hexdigest()


def build_request(job: Job, company_name: str) -> LLMRequest:
    """Build the model request for one posting (tier PUBLIC; essential for the shortlist)."""
    text = (job.raw_text or "")[:MAX_POSTING_CHARS]
    prompt = render(
        load_prompt(PROMPT_NAME, PROMPT_VERSION),
        company=company_name,
        title=job.title,
        location=job.location or "not listed",
        posting=text or "(no description)",
    )
    return LLMRequest(prompt=prompt, tier=PrivacyTier.PUBLIC, max_tokens=1200, essential=True)


def extract_fields(
    router: Router, job: Job, routes: Sequence[str], company: str | None = None
) -> JobFields:
    """Ask the model for `job`'s fields. Raises `ValidationFailed` if no route answers validly.

    `company` defaults to the job's company; evals pass it for jobs that aren't saved.
    """
    name = company if company is not None else job.company.name
    return complete_validated(router, build_request(job, name), JobFields, routes=routes)


def extract_and_save(
    session: Session, router: Router, job: Job, routes: Sequence[str]
) -> JobFields | None:
    """Extract and store a job's fields; returns None if this prompt version already did."""
    saved = job.structured_fields
    digest = posting_hash(job)
    if (
        saved.get("prompt_version") == PROMPT_VERSION
        and saved.get("text_sha256") == digest
        and "fields" in saved
    ):
        return None
    fields = extract_fields(router, job, routes)
    fields = fields.model_copy(update={"deadline": _deadline_year(job, fields.deadline)})
    job.structured_fields = {
        "fields": fields.model_dump(mode="json"),
        "prompt_version": PROMPT_VERSION,
        "text_sha256": digest,
        "extracted_at": utcnow().isoformat(),
    }
    session.commit()
    return fields
