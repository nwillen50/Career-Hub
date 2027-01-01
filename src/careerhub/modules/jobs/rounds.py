"""Which deadline counts when a posting has several (CH-366).

"Round 1: October 15; Round 2: January 20", "Priority deadline: October 15, then rolling": once the
first date has passed, the job is still open. A model returns one date and doesn't know today's.
So each date in the posting is read with the words in front of it, without a model call.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_NAME = rf"(?P<{{0}}>{'|'.join(_MONTHS)})[a-z]{{{{0,6}}}}\.?"
_DATE = re.compile(
    rf"\b{_NAME.format('m1')}\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s*\(?(?P<y1>20\d\d)\b)?"
    rf"|\b(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_NAME.format('m2')},?\s+(?P<y2>20\d\d)\b"
    r"|(?<![\d/.-])(?P<m3>\d{1,2})[/.-](?P<d3>\d{1,2})[/.-](?P<y3>20\d\d|\d\d)(?![\d/.-])"
    r"|(?<![\d/.-])(?P<y4>20\d\d)-(?P<m4>\d{1,2})-(?P<d4>\d{1,2})(?!\d)",
    re.I,
)
#: The words in front of a date reach back this far, to the date before, or to the sentence's start.
_LABEL = 60
_SENTENCE = re.compile(r"[.!?;]\s")
#: A date after which the job is still open.
_EARLY = re.compile(
    r"\bpriority\b|\bround (?:1|one|i)\b|\bfirst[- ]round\b(?! interview)"
    r"|\bearly[- ](?:(?:application|admission)s? )?(?:decision|action|deadline|date|round"
    r"|consideration|review)\b",
    re.I,
)
#: One round of several. A later one may follow, but without one this was the end.
_ROUND = re.compile(r"\b(?:round (?:\d|two|three|ii|iii)|(?:second|third)[- ]round)\b", re.I)
#: What makes a date the last day to apply.
_END = re.compile(
    r"\bfinal\b|\blast\b|\bregular\b|\bclos(?:e|es|ed|ing)\b|\bdeadline\b"
    r"|\bappl(?:y|ications?) by\b|\b(?:due|until|no later than)\b",
    re.I,
)


@dataclass(frozen=True)
class _Mention:
    """One date in a posting: its year if it has one, and the words in front of it."""

    month: int
    day: int
    year: int | None
    label: str

    @property
    def early(self) -> bool:
        """Say whether the job stays open after this date.

        "Priority deadline" is early, though "deadline" alone isn't. "First round, final deadline"
        is the end.
        """
        found = list(_EARLY.finditer(self.label))
        after = self.label[found[-1].end() :] if found else ""
        return bool(found) and not _END.search(
            re.sub(r"^\W*(?:application )?deadline\b", "", after)
        )

    @property
    def later(self) -> bool:
        """Say whether this date can be the next one to apply by."""
        return not self.early and bool(_ROUND.search(self.label) or _END.search(self.label))

    def falls_on(self, day: date) -> bool:
        """Say whether this is `day`, as far as the posting says."""
        return (self.month, self.day) == (day.month, day.day) and self.year in (None, day.year)

    def first_after(self, day: date) -> date | None:
        """Return the date, and without a year its first time after `day`."""
        years = (self.year,) if self.year else (day.year, day.year + 1)
        for year in years:
            try:
                found = date(year, self.month, self.day)
            except ValueError:  # "May 32", or February 29 in another year
                continue
            if found > day:
                return found
        return None


def _mentions(text: str) -> list[_Mention]:
    """Return every date in `text`, in order."""
    found, end = [], 0
    for match in _DATE.finditer(text):
        label = text[max(end, match.start() - _LABEL) : match.start()]
        label = _SENTENCE.split(label)[-1]
        end = match.end()
        part = match.groupdict()
        form = next(n for n in "1234" if part[f"m{n}"])
        month, year = part[f"m{form}"], part[f"y{form}"]
        number = int(month) if month.isdecimal() else _MONTHS.index(month[:3].lower()) + 1
        whole = None if year is None else int(year) + (2000 if len(year) == 2 else 0)
        found.append(_Mention(number, int(part[f"d{form}"]), whole, label))
    return found


def open_round(text: str | None, deadline: date | None, today: date) -> date | None:
    """Return the deadline that counts on `today`, when `deadline` was read from `text`.

    One that hasn't passed stays, and so does one the posting doesn't call a first or an early one.
    After such a date comes the next one to apply by. If all of them have passed, the last one is
    the deadline. If the posting gives no other, there is none: the job is open until it is filled.
    """
    if deadline is None or deadline >= today:
        return deadline
    mentions = _mentions(" ".join((text or "").split()))
    here = [mention for mention in mentions if mention.falls_on(deadline)]
    early = [mention.early for mention in here]
    if not here or not all(e or _ROUND.search(m.label) for e, m in zip(early, here, strict=True)):
        return deadline
    others = [mention.first_after(deadline) for mention in mentions if mention.later]
    later = [day for day in others if day is not None]
    if ahead := [day for day in later if day >= today]:
        return min(ahead)
    if later:
        return max(later)
    return None if all(early) else deadline
