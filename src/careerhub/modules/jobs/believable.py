"""Tell a model's misreadings from facts: pay and graduation dates (CH-225, CH-228).

A model sometimes returns hourly or monthly pay as if it were yearly, thousands (120 for $120K),
or a range whose end is before its start. Those must not reject a job, lower its score, or be shown
as what the posting says. The saved answer is left as it is; readers of it go through here.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from typing import Any

#: Less than this is not full-time yearly pay in US dollars (the federal minimum wage is about
#: $15,000 a year): it is an hourly or monthly rate, or thousands.
LOWEST_YEARLY_PAY = 20_000


def believable_pay(low: int | None, high: int | None) -> bool:
    """Say whether a stated pay range can be yearly dollars. No pay at all is believable.

    A minimum of 0 only means the posting gave no minimum, and a top of 0 with a real minimum means
    it gave no top. A top of 0 alone is a misreading.
    """
    if low and not high:
        high = None
    if any(pay is not None and pay < LOWEST_YEARLY_PAY for pay in (low or None, high)):
        return False
    return not low or high is None or low <= high


def believable_window(earliest: date | None, latest: date | None) -> bool:
    """Say whether a graduation window makes sense: its end is after its start.

    A window of one day is a misread "class of 2027", not a rule about that day.
    """
    return earliest is None or latest is None or earliest < latest


#: Words that make a year beside them a graduation year, and not a copyright or funding news.
_GRADUATING = re.compile(
    r"\b(?:(?:under|post)?grad\w*|class(?:es)?\s+of|cohort|degrees?|students?|(?:final|senior) year"
    r"|bachelor\w*|master\w*|ph\.?\s?d|b\.?s|m\.?s|complet\w+|enrolled|campus|alum\w*)\b",
    re.I,
)
_NOT_THEIR_YEAR = re.compile(r"(?:\u00a9|\(c\)|\bcopyright)[^\n\d]{0,20}\d{4}", re.I)


def states_year(text: str | None, day: date | None) -> bool:
    """Say whether a posting's `text` has the graduation year of `day` ("2027", "'27", "2026/27").

    The year must be in the same sentence as a word about graduating, or under a heading with one:
    "(c) 2025 Acme" and "We raised $40M in 2025" don't say who the job is for (CH-312).

    "Within 12 months of graduating" leaves the year to the model, which doesn't know today's date
    (as with deadlines, CH-296). With no text or no date there is nothing to doubt.
    """
    if day is None or not (text or "").strip():
        return True
    short = rf"['\u2018\u2019/\u2013-]\s?{day:%y}"
    year = re.compile(rf"(?:(?<!\d){day.year}|{short})(?!\d)")
    heading = ""
    for part in re.split(r"\n+|(?<=[a-z\d)][.!?;])\s+(?=[A-Z])", text or ""):
        found = _NOT_THEIR_YEAR.sub(" ", part)
        if year.search(found) and _GRADUATING.search(f"{heading} {found}"):
            return True
        if part.strip():
            heading = part if len(part) < 80 and part.rstrip().endswith(":") else ""
    return False


def _day(value: object) -> date | None:
    """Return a saved date (ISO text in the database), or None."""
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def believable_facts(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of a posting's saved facts with misread pay and dates set to None."""
    facts = dict(fields)
    if not believable_pay(facts.get("salary_min_usd"), facts.get("salary_max_usd")):
        facts.update(salary_min_usd=None, salary_max_usd=None)
    elif facts.get("salary_max_usd") == 0:
        facts["salary_max_usd"] = None
    window = _day(facts.get("graduation_earliest")), _day(facts.get("graduation_latest"))
    if not believable_window(*window):
        facts.update(graduation_earliest=None, graduation_latest=None)
    return facts
