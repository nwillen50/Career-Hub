"""Which deadline counts when a posting has several (CH-366).

"Round 1: October 15; Round 2: January 20", "Priority deadline: October 15, then rolling": once the
first date has passed, the job is still open. A model returns one date and doesn't know today's.
So each date in the posting is read with its own words, without a model call. Only a date whose
words are about applying can take the place of one that passed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_NAME = rf"(?P<{{0}}>{'|'.join(_MONTHS)})[a-z]{{{{0,6}}}}\.?"
#: "1 December" without a year: only whole names, as "10 marketing jobs" and "5 may" are no dates,
#: and not the number of a round or the day of the next date ("Round 1 December 15").
_MONTH_BEHIND = (
    r"(?=\d+[a-z]*\s+(?:of\s+)?(?:january|february|march|april|(?-i:May)|june|july|august|september"
    r"|october|november|december|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\b(?!\.?\s+\d))"
)
_DATE = re.compile(
    rf"\b{_NAME.format('m1')}\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s*\(?(?P<y1>20\d\d)\b)?"
    rf"|\b(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_NAME.format('m2')},?\s+(?P<y2>20\d\d)\b"
    rf"|(?<!round )\b{_MONTH_BEHIND}(?P<d5>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?"
    rf"{_NAME.format('m5')}(?P<y5>(?!))?"
    r"|(?<![\d/.-])(?P<m3>\d{1,2})[/.-](?P<d3>\d{1,2})[/.-](?P<y3>20\d\d|\d\d)(?![\d/-]|\.\d)"
    r"|(?<![\d/.-])(?P<y4>20\d\d)-(?P<m4>\d{1,2})-(?P<d4>\d{1,2})(?!\d)",
    re.I,
)
#: "11:59 p.m. ET" ends no sentence.
_SENTENCE = re.compile(r"(?<![ap]\.m)[.!?;]\s", re.I)
#: A time after a date says nothing about the date: "January 20, 2027 at 5 PM ET".
_ONLY_A_TIME = re.compile(
    r"[\W_]*(?:(?:at|by|before)\s+)?(?:[\d:]+\s*(?:[ap]\.?m\.?)?|midnight|noon)?"
    r"[\W_]*(?:[a-z]{2,4})?[\W_]*",
    re.I,
)
#: A date after which the job is still open.
_EARLY = re.compile(
    r"\bpriority (?:deadline|dates?|consideration|review|round|applications?)\b"
    r"|\bround (?:1|one|i)\b|\bfirst[- ]round\b"
    r"|\bearly[- ](?:(?:application|admission)s? )?(?:decision|action|deadline|date|round"
    r"|consideration|review)\b"
    r"|\bearly applications?(?: (?:are |is )?(?:due|by|deadline|closes?))*[\s:(-]*$",
    re.I,
)
#: The same in the words of labs and universities, which may also stand after the date:
#: "Applications received by December 15 will receive full consideration" (CH-371).
#: So may "priority will be given to applications received by December 15" (CH-373).
_CONSIDERED = re.compile(
    r"\b(?:full|best|first) consideration\b"
    r"|\bpriority (?:will be |is )?given to (?:\w+ ){0,4}(?:applications|apply|applying|submi\w+)\b"
    r"|\bgiven (?:\w+ )?priority\b|\bfor priority\b",
    re.I,
)
_REVIEW_BEGINS = re.compile(
    r"\breview(?:ing)? of applications (?:will )?(?:begins?|starts?)\b"
    r"|\b(?:begin|start)s? (?:to )?review(?:ing)? (?:of )?(?:\w+ )?applications"
    r"(?: (?:on|from|starting|as of))*[\s:,]*$",
    re.I,
)
#: "After this date", "after the deadline", "after January 5", but not "after the job is filled".
_AFTER = (
    r"(?<!until )\bafter (?:that|this|it|then|midnight|the (?:\w+ )?(?:deadline|date)"
    rf"|(?:{'|'.join(_MONTHS)})[a-z]*\.? \d|\d)"
)
#: "Late applications will not be accepted": then the date was the end, whatever else it says.
_NO_LATER = re.compile(
    r"\blate applications\b[^.\n]{0,30}\bnot\b|\bapplications? (?:received|submitted|sent) after\b"
    r"[^.\n]{0,40}\bnot be\b"
    r"|\bapplications?\b[^.\n]{0,20}\bnot (?:be )?(?:accepted|considered|reviewed)\b[^.\n]{0,20}"
    rf"{_AFTER}|\bno (?:\w+ )?applications\b[^.\n]{{0,40}}{_AFTER}"
    r"|\b(?:not|cannot|can't|won't) (?:accept|consider|review) (?:\w+ )?applications\b[^.\n]{0,40}"
    rf"{_AFTER}",
    re.I,
)
#: After an early word, these say that the date is the end all the same.
_THE_END = re.compile(
    r"\b(?:final|last|regular|clos(?:e|es|ing))\b|, (?:but )?the deadline\b"
    r"|\bby the (?:application )?deadline (?:of|on)\b",
    re.I,
)
#: One round of several. A later one may follow, but without one this was the end.
_ROUND = re.compile(
    r"\b(?:round (?:\d|two|three|ii|iii)|(?:first|second|third|final|last)[- ]round)\b", re.I
)
#: "December 1 (Round 1), January 12 (Round 2)": here the words stand behind their date.
_ROUND_BEHIND = re.compile(r"\s*\((?P<label>[^()\n]{0,20}\bround\b[^()\n]{0,10})\)", re.I)
#: A day to apply by. A date about anything else never takes the place of a deadline.
_APPLYING = re.compile(
    r"\bappl(?:y|ications?)\b|\bdeadline\b|\bclos(?:e|es|ing)\b|\bopen until\b|\bexpires?\b"
    r"|\baccepted (?:until|through)\b|\bsubmi(?:t|ssions?)\b",
    re.I,
)
_OTHER = re.compile(
    r"\b(?:graduat(?:e[sd]?|ing|ion)\b(?! (?:program|scheme|role))|degree|starts?|starting|begins?"
    r"|runs?|interview\w*|offers?|decisions? by|updated|posted|opens?\b(?! until)|events?|sessions?"
    r"|webinar|rsvp|register|notif\w+|funding)\b",
    re.I,
)


@dataclass(frozen=True)
class _Mention:
    """One date in a posting: its year if it has one, and the words that go with it."""

    month: int
    day: int
    year: int | None
    label: str
    #: The words behind the date, to its sentence's end.
    after: str = ""

    @property
    def considered(self) -> bool:
        """Say whether the date is only when a lab or a university starts to look."""
        about = f"{self.label} {self.after}"
        return bool(_CONSIDERED.search(about) or _REVIEW_BEGINS.search(self.label))

    @property
    def early(self) -> bool:
        """Say whether the job stays open after this date, such as a priority deadline."""
        if self.considered:
            return _THE_END.search(self.label) is None
        found = _EARLY.search(self.label)
        if found is None or _OTHER.search(self.label):
            return False
        return _THE_END.search(self.label, found.end()) is None

    @property
    def later(self) -> bool:
        """Say whether this date can be the next one to apply by."""
        about = _ROUND.search(self.label) or _APPLYING.search(self.label)
        return bool(about) and not self.early and not _OTHER.search(self.label)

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
    """Return every date in `text`, in order, each with the words of its own sentence and line.

    The words stand in front of the date ("Round 2: January 20"), or behind it in a list whose lines
    begin with a date. A date alone on its line goes with the line above.
    """
    found: list[_Mention] = []
    above = ""
    for line in (" ".join(line.split()) for line in text.split("\n")):
        dates = list(_DATE.finditer(line))
        date_first = bool(dates) and not re.search(r"\w", line[: dates[0].start()])
        end = 0
        for n, match in enumerate(dates):
            label = _SENTENCE.split(line[end : match.start()])[-1]
            end = match.end()
            until = dates[n + 1].start() if n + 1 < len(dates) else len(line)
            after = _SENTENCE.split(line[end:until])[0]
            if date_first:
                label = above if _ONLY_A_TIME.fullmatch(after) else after
            if behind := _ROUND_BEHIND.match(after):
                label = behind["label"]
            found.append(_mention(match, label, after))
        above = line or above
    return found


def _mention(match: re.Match[str], label: str, after: str) -> _Mention:
    part = match.groupdict()
    form = next(n for n in "12345" if part[f"m{n}"])
    month, year = part[f"m{form}"], part[f"y{form}"]
    number = int(month) if month.isdecimal() else _MONTHS.index(month[:3].lower()) + 1
    whole = None if year is None else int(year) + (2000 if len(year) == 2 else 0)
    return _Mention(number, int(part[f"d{form}"]), whole, label, after)


def open_round(text: str | None, deadline: date | None, today: date) -> date | None:
    """Return the deadline that counts on `today`, when `deadline` was read from `text`.

    One that hasn't passed stays, and so does one the posting doesn't call a first or an early one.
    After such a date comes the next one to apply by. If all of them have passed, the last one is
    the deadline. If the posting gives no other, there is none: the job is open until it is filled.
    """
    if deadline is None or deadline >= today:
        return deadline
    mentions = _mentions(text or "")
    here = [mention for mention in mentions if mention.falls_on(deadline)]
    early = [mention.early for mention in here]
    if not here or not all(e or _ROUND.search(m.label) for e, m in zip(early, here, strict=True)):
        return deadline
    # Without a year, only a date further on in the posting can be a later one. Any other is a round
    # before this one, and "the first such day after it" would be next year's.
    last = max(n for n, mention in enumerate(mentions) if mention.falls_on(deadline))
    others = [
        mention.first_after(deadline)
        for n, mention in enumerate(mentions)
        if mention.later and (mention.year or n > last)
    ]
    later = [day for day in others if day is not None]
    if not later and any(m.considered for m in here) and _NO_LATER.search(text or ""):
        return deadline  # with a later date, "none are accepted after" is about that one
    if ahead := [day for day in later if day >= today]:
        return min(ahead)
    if later:
        return max(later)
    return None if all(early) else deadline
