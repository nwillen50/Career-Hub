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
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from careerhub.core.models import Job, utcnow
from careerhub.core.settings import load_settings
from careerhub.llm import LLMRequest, PrivacyTier, Router
from careerhub.llm.validated import complete_validated
from careerhub.modules.jobs.age import EARLIEST
from careerhub.modules.jobs.rounds import open_round
from careerhub.profile.redact import redact_public_contacts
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
#: The posting date may be its last edit, and boards are often edited after a deadline (CH-303).
_JUST_PASSED = timedelta(days=90)
#: A year further back is not a model's guess but a stand-in for "none" ("1970-01-01").
_GUESS_YEARS = 10
#: How many characters of a posting's end are always sent: the pay and work mode that a source gives
#: outside the text are added there.
_KEPT_END = 300


def _day_with_year(day: date) -> str:
    """Return a pattern for this day with its year ("Feb. 1, 2027", "1/2/2027", "1-Feb-2027")."""
    month, number = rf"{day:%b}\w*\.?", rf"0?{day.day}(?:st|nd|rd|th)?"
    hour = r"(?:,? (?:at |by )?[\d:]+ ?(?:[ap]\.?m\.?)?(?: [a-z]{2,4})?)?"  # "at 5 pm ET"
    short = rf"(?:{day.year}|{day:%y})"
    forms = (
        rf"{month}\s*{number}{hour}(?:,\s*|\s+)\(?{day.year}",
        rf"{number}[\s-]+(?:of\s+)?{month},?[\s-]+{day.year}",
        rf"{day.year}[-/.]0?{day.month}[-/.]0?{day.day}",
        rf"0?{day.month}[-/.]0?{day.day}[-/.]{short}",
        rf"0?{day.day}[-/.]0?{day.month}[-/.]{short}",  # the day first, as in Europe
    )
    return rf"\b(?:{'|'.join(forms)})(?:\b|(?=T\d))"


def _states_day(text: str, day: date) -> bool:
    """Say whether `text` has this day with its year, other than as the date of a figure.

    "As of December 31, 2025, we manage $50 billion" is no deadline (CH-312). `text` has single
    spaces only: long runs of them would make the search very slow.
    """
    stated = _day_with_year(day)
    figures = rf"\b(?:as of|(?:year|quarter|period) end(?:ed|ing)|since) (?:the )?{stated}"
    return re.search(stated, re.sub(figures, " ", text, flags=re.I), re.I) is not None


#: The months in German, French, Spanish, Italian, Portuguese and Dutch.
_MONTHS_ABROAD = (
    "januar|janvier|enero|gennaio|janeiro|januari|janv|ene|gen",
    "februar|f\u00e9vrier|febrero|febbraio|fevereiro|februari|f\u00e9vr|fev",
    "m\u00e4rz|mars|marzo|mar\u00e7o|maart|m\u00e4r|mrt",
    "avril|abril|aprile|avr|abr",
    "mai|mayo|maggio|maio|mei|mag",
    "juni|juin|junio|giugno|junho|giu",
    "juli|juillet|julio|luglio|julho|juil|lug",
    "ao\u00fbt|agosto|augustus|ago",
    "septembre|septiembre|settembre|setembro|set",
    "oktober|octobre|octubre|ottobre|outubro|okt|ott|out",
    "novembre|noviembre|novembro",
    "dezember|d\u00e9cembre|diciembre|dicembre|dezembro|dez|d\u00e9c|dic",
)


def _names_day(text: str, day: date) -> bool:
    """Say whether `text` can mean this day: "December", "31st", "12/31", "end of the year"."""
    month, number = rf"0?{day.month}", rf"0?{day.day}"
    name = "(?-i:May|MAY)" if day.month == 5 else rf"(?:{day:%B}|{day:%b}|{day:%b}t)"
    abroad = _MONTHS_ABROAD[day.month - 1]
    ways = [
        # Not "decisions" or "you may", but "Dec15" and "15Dec".
        rf"(?<![^\W\d_]){name}(?![^\W\d_])",
        # A short name abroad ("15. Dez.") only behind a number: "set" and "out" are words.
        rf"\b(?:\d{{1,2}}\.?\s?(?:de\s)?|(?=\w{{4}}))(?:{abroad})(?![^\W\d_])",
        rf"(?<!\d)(?:{month}\s?[-/.]\s?{number}|{number}\s?[-/.]\s?{month})(?!\d)",
        rf"\b{day.day}(?:st|nd|rd|th)\b",
    ]
    if (day + timedelta(days=1)).day == 1:
        ways.append(r"\bend of (?:the |this )?month\b")
    if (day.month, day.day) == (12, 31):
        ways.append(r"\bend of (?:the |this )?(?:calendar )?year\b|\byear[- ]end\b")
    return re.search("|".join(ways), text, re.I) is not None


def _current_deadline(
    job: Job, deadline: date | None, saved: Mapping[str, Any]
) -> tuple[date | None, str | None]:
    """Return the deadline that counts today, and the first round's that it took the place of.

    The first one is kept, so that a later reading of the same words gives it the same year.
    """
    first = saved.get("first_round")
    if deadline is None or deadline >= utcnow().date():  # no settings are read for most jobs
        return deadline, first
    today = utcnow().astimezone(ZoneInfo(load_settings().timezone)).date()
    if deadline < today and job.raw_text and not _names_day(job.raw_text, deadline):
        return None, first  # the model's own: it would hide a good job for nothing (CH-384)
    current = open_round(job.raw_text, deadline, today)
    return current, first if current == deadline else first or deadline.isoformat()


def _first_round(saved: Mapping[str, Any], deadline: date | None) -> date | None:
    """Return the saved first round's date, if `deadline` is that day read again."""
    try:
        first = date.fromisoformat(str(saved.get("first_round")))
    except ValueError:  # there was none
        return None
    same = deadline and (deadline.month, deadline.day) == (first.month, first.day)
    return first if same else None


def _deadline_year(
    job: Job, deadline: date | None, read_on: date | None = None, before: date | None = None
) -> date | None:
    """Return the deadline in the right year when the posting gives none (CH-296).

    "Apply by February 1" leaves the year to the model, which doesn't know today's date. Read as
    last year's, it would send a good job to the end of every list. The first such day after the
    posting date is meant, or one that had only just passed by then. A year that the posting does
    state is believed, and so is a later one: a job shown too long costs less than one lost.
    """
    text = " ".join((job.raw_text or "").split())
    if deadline is None or _states_day(text, deadline):
        return deadline
    if job.posted_on and job.posted_on >= EARLIEST:
        # An edit moves the posting date on many boards, long after the deadline. A deadline read
        # back then isn't moved by it, and nor is one the posting still gives (`before`).
        same = before and (before.month, before.day) == (deadline.month, deadline.day)
        if before and same and before >= job.posted_on - _LONG_PAST:
            return before
        posted = min(job.posted_on, read_on or job.posted_on)
        # One posted long ago and still open means its next such day (CH-327).
        earliest = max(posted - _JUST_PASSED, job.first_seen_at.date() - _LONG_PAST)
    else:
        earliest = job.first_seen_at.date() - _LONG_PAST
    if deadline.year < earliest.year - _GUESS_YEARS:
        return None
    year, day = deadline.year, (deadline.month, deadline.day)
    while (year, *day) < (earliest.year, earliest.month, earliest.day):
        year += 1
    try:
        return deadline.replace(year=year)
    except ValueError:  # February 29, in a year without one
        return None


def posting_hash(job: Job) -> str:
    """Hash the posting as the model sees it, so changed text means re-extraction."""
    material = "\n".join([job.title, job.location or "", job.raw_text or ""])
    return hashlib.sha256(material.encode()).hexdigest()


def fitted(text: str, limit: int = MAX_POSTING_CHARS) -> str:
    """Cut a long posting's middle: boards state pay, work mode and contract at the end (CH-296)."""
    if len(text) <= limit:
        return text
    gap = "\n...\n"
    return f"{text[: limit - _KEPT_END - len(gap)]}{gap}{text[-_KEPT_END:]}"


class _Reading(JobFields):
    """An answer that says something about at least one field (CH-353).

    "{}" and '{"job": {...}}' are valid as `JobFields`, with every fact unknown. Saved like that, a
    senior job passed the filters, and was never read again.
    """

    @model_validator(mode="before")
    @classmethod
    def _says_something(cls, answer: Any) -> Any:
        if isinstance(answer, dict) and not cls.model_fields.keys() & answer.keys():
            raise ValueError("the answer has none of the fields asked for, at its top level")
        return answer


def build_request(job: Job, company_name: str) -> LLMRequest:
    """Build the model request for one posting (tier PUBLIC; essential for the shortlist).

    How to reach a recruiter is Personal, and no field needs it, so it is left out (CH-374).
    """
    text = fitted(redact_public_contacts(job.raw_text or ""))
    prompt = render(
        load_prompt(PROMPT_NAME, PROMPT_VERSION),
        company=company_name,
        title=redact_public_contacts(job.title),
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
    read = complete_validated(router, build_request(job, name), _Reading, routes=routes)
    return JobFields.model_validate(read.model_dump())


def repair_deadline(session: Session, job: Job) -> None:
    """Correct a deadline without a model call: its year, and a first round that has passed.

    The year of one read before CH-296 is corrected once: later on, the posting date may be an edit
    made long after the deadline. Whether a first round has passed is looked at each night.
    """
    saved = job.structured_fields
    try:
        deadline = date.fromisoformat(str(saved["fields"].get("deadline")))
    except ValueError:  # there is none
        deadline = None
    if saved.get("deadline_checked"):
        current, first = _current_deadline(job, deadline, saved)
        if current != deadline:
            fields = {**saved["fields"], "deadline": current.isoformat() if current else None}
            job.structured_fields = {**saved, "fields": fields, "first_round": first}
            session.commit()
        return
    try:
        read_on = date.fromisoformat(str(saved.get("extracted_at"))[:10])
    except ValueError:
        read_on = None
    right, first = _current_deadline(job, _deadline_year(job, deadline, read_on), saved)
    fields = {**saved["fields"], "deadline": right.isoformat() if right else None}
    job.structured_fields = {
        **saved, "fields": fields, "deadline_checked": True, "first_round": first,
    }  # fmt: skip
    session.commit()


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
        repair_deadline(session, job)
        return None
    fields = extract_fields(router, job, routes)
    try:  # what the posting said the last time, if its year was looked at then
        known = saved["fields"]["deadline"] if saved.get("deadline_checked") else None
        before = date.fromisoformat(str(known))
    except (KeyError, ValueError):
        before = None
    before = _first_round(saved, fields.deadline) or before
    read = _deadline_year(job, fields.deadline, before=before)
    deadline, first = _current_deadline(job, read, saved)
    fields = fields.model_copy(update={"deadline": deadline})
    job.structured_fields = {
        "fields": fields.model_dump(mode="json"),
        "prompt_version": PROMPT_VERSION,
        "text_sha256": digest,
        "deadline_checked": True,
        "first_round": first,
        "extracted_at": utcnow().isoformat(),
    }
    session.commit()
    return fields
