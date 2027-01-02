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
#: More than this is another currency, or a zero too many, and so is a top this many times the
#: minimum: "$120,000 to $1,500,000".
HIGHEST_YEARLY_PAY = 2_000_000
WIDEST_PAY_RANGE = 10


def believable_pay(low: int | None, high: int | None) -> bool:
    """Say whether a stated pay range can be yearly dollars. No pay at all is believable.

    A minimum of 0 only means the posting gave no minimum, and a top of 0 with a real minimum means
    it gave no top. A top of 0 alone is a misreading, and so is pay in the millions.
    """
    if low and not high:
        high = None
    if any(pay is not None and pay < LOWEST_YEARLY_PAY for pay in (low or None, high)):
        return False
    if any(pay is not None and pay > HIGHEST_YEARLY_PAY for pay in (low, high)):
        return False
    return not low or high is None or low <= high <= low * WIDEST_PAY_RANGE


def believable_window(earliest: date | None, latest: date | None) -> bool:
    """Say whether a graduation window makes sense: its end is after its start.

    A window of one day is a misread "class of 2027", not a rule about that day.
    """
    return earliest is None or latest is None or earliest < latest


#: Words that make a year near them a graduation year, and not a copyright or funding news.
_GRADUATING = re.compile(
    r"\b(?:(?:under|post)?grad\w*|class(?:es)?\s+(?:of|year)|cohort|degrees?|students?|diploma"
    r"|(?:final|senior|penultimate)[- ]year|rising (?:junior|senior)s?|finish\w*|conferr\w*"
    r"|conferral|commencement|bachelor\w*|master\w*|ph\.?\s?d|b\.?sc?|b\.?a|b\.?eng|b\.?tech|m\.?sc?"
    r"|mba|complet\w+|enrolled|campus|alum\w*|early career|universit\w+|college|school|studies)\b",
    re.I,
)
_COPYRIGHT = re.compile(r"(?:\u00a9|\(c\)|\bcopyright)[^\n\d]{0,20}\d{4}", re.I)
_COMPANY_NEWS = re.compile(
    r"\b(?:raised|founded|funding|series [a-f]|since|revenue|award\w*|best|launched|established"
    r"|ipo|acquired|named|ranked|grew|growth)\b",
    re.I,
)
#: What another date in a posting is about: when to apply, or when the job starts.
_OTHER_DATE = re.compile(r"\b(?:apply|applications?|clos(?:es?|ing)|deadline|posted)\b", re.I)
_START = re.compile(r"\b(?:starts?|starting|begins?|beginning)\b", re.I)
#: Such a word is about a date only this close before it: not in "Apply if you graduate by ...".
_CLOSE = 40
#: How many lines a heading such as "Graduation window" covers.
_HEADING_LINES = 6


def states_year(text: str | None, day: date | None) -> bool:
    """Say whether a posting's `text` has the graduation year of `day` ("2027", "'27", "2026/27").

    The year must be near a word about graduating: in the same sentence, right after one, or in the
    lines below a heading with one. "(c) 2025 Acme" and "We raised $40M in 2025" don't say who the
    job is for (CH-312).

    "Within 12 months of graduating" leaves the year to the model, which doesn't know today's date
    (as with deadlines, CH-296). With no text or no date there is nothing to doubt.
    """
    if day is None or not (text or "").strip():
        return True
    short = rf"['\u2018\u2019/\u2013-]\s?{day:%y}"
    return _near_graduating(text or "", re.compile(rf"(?:(?<!\d){day.year}|{short})(?!\d)"))


def graduates_by_january(text: str, day: date | None) -> bool:
    """Say whether a posting itself has January, or its first day, of the year of `day` as a limit.

    A model writes "graduating in 2026 or 2027" as January 1 of each year. "Graduated by January 1,
    2027" is a real limit; "Apply by January 15, 2027" and "Interviews begin in January" are not
    about graduating (CH-346).
    """
    if day is None:
        return False
    year = rf"(?:{day.year}|['\u2018\u2019]{day:%y})"
    january = re.compile(
        rf"\bjan(?:uary|\.)?,?\s+(?:0?1(?:st)?,?\s+)?(?:of\s+)?{year}(?!\d)"
        rf"|(?<![\d/])0?1/(?:0?1/)?(?:{day.year}|{day:%y})(?![\d/])|(?<!\d){day.year}-01(?!\d)",
        re.I,
    )
    return _near_graduating(text, january, strict=True)


#: "Spring 2027", "spring semester 2027", "spring term of 2027".
TERM = r"(?:(?:semester|term)\s+)?(?:of\s+)?"


def graduates_in_spring(text: str, day: date) -> bool:
    """Say whether an end of March or April stands for the spring term of that year (CH-349).

    Only if the posting says "Spring 2027" about graduating, and not the month itself: "graduate by
    March 2027. The role starts in Spring 2027" has a real limit.
    """
    names, numbers = r"mar(?:ch)?|apr(?:il)?", "0?[34]"
    return day.month in (3, 4) and _is_a_term(
        text, day, r"spring\s*(?:/\s*summer\s*)?", names, numbers
    )


def graduates_in_fall(text: str, day: date) -> bool:
    """Say whether an end of September to November stands for the fall term, which ends in December.

    Only for "Fall 2026 graduates" or "graduating in Fall 2026": in a title such as "New Grad (Fall
    2026)" it is when the job starts. Not when the posting states the month itself (CH-366).
    """
    term = rf"(?:fall|autumn)\s*{TERM}{day.year}"
    asked = re.compile(
        rf"\b{term}\s+(?:graduates|grads)\b|\bgraduat(?:e|es|ing|ion)\s+(?:in|by)\s+(?:the\s+)?{term}\b",
        re.I,
    )
    names, numbers = r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?", "(?:0?9|1[01])"
    return (
        day.month in (9, 10, 11)
        and asked.search(text) is not None
        and _is_a_term(text, day, r"(?:fall|autumn)\s*", names, numbers)
    )


def _is_a_term(text: str, day: date, term: str, names: str, numbers: str) -> bool:
    """Say whether a posting names a term of the year of `day` about graduating, and no month."""
    year = rf"(?:{day.year}|['\u2018\u2019]{day:%y})(?!\d)"
    named = re.compile(rf"\b{term}{TERM}{year}", re.I)
    month = re.compile(
        rf"\b(?:{names})\b\.?,?\s+(?:\d{{1,2}},?\s+)?(?:of\s+)?{year}"
        rf"|(?<![\d/]){numbers}/(?:\d{{1,2}}/)?(?:{day.year}|{day:%y})(?![\d/])"
        # "You will have graduated by September"
        rf"|\b(?:graduat\w*|degree)\b[^.\n]{{0,30}}\bby\s+(?:the\s+end\s+of\s+)?(?:{names})\b",
        re.I,
    )
    return _near_graduating(text, named, strict=True) and not _near_graduating(
        text, month, strict=True
    )


_SEASON_OR_MONTH = (
    r"(?:spring|summer|fall|autumn|winter|semester|term|jan\w*|feb\w*|mar\w*|apr\w*|may|june?|july?"
    r"|aug\w*|sep\w*|oct\w*|nov\w*|dec\w*)\.?,?\s+(?:of\s+)?"
)


def asks_for_class(text: str, year: int) -> bool:
    """Say whether a posting wants the "class of 2027" or "2027 graduates" as a whole (CH-366).

    "Spring 2027 graduates" and "graduate between January and June 2027" are only part of a year.
    """
    if re.search(rf"\b{_SEASON_OR_MONTH}{year}\s+(?:\w+\s+)?grad", text, re.I) or re.search(
        rf"\bjan(?:uary|\.)?(?:\s+(?:and|to|through|until)\s+|\s*[-\u2013]\s*)\w+\.?\s+{year}",
        text,
        re.I,
    ):
        return False
    # A title "New Grad 2027" over "graduating in Spring 2027" is for the spring, unless the posting
    # names the winter before too.
    season = re.compile(rf"\b(?:spring|summer)\s+{TERM}{year}\b", re.I)
    winter = re.compile(rf"\b(?:dec\w*\.?|fall|autumn|winter)\s+{TERM}{year - 1}\b", re.I)
    if _near_graduating(text, season, strict=True) and not winter.search(text):
        return False
    short = rf"(?:{year}|['\u2018\u2019]{year % 100:02d})(?!\d)"
    return bool(
        re.search(
            rf"\bclass(?:es)?\s+of\s+[^.;\n]{{0,12}}?{short}|\b{year}\s+(?:\w+\s+)?grad"
            rf"|\bgrad(?:uate)?s?\s*[,(-]?\s*(?:class\s+)?(?:of\s+)?{short}",
            text,
            re.I,
        )
    )


def _is_another_date(part: str, at: int, strict: bool) -> bool:
    """Say whether the date at `at` is one for applying (with `strict`, also for starting)."""
    before = part[max(at - _CLOSE, 0) : at]
    kinds = (_OTHER_DATE, _START) if strict else (_OTHER_DATE,)
    last = max((found.start() for kind in kinds for found in kind.finditer(before)), default=-1)
    graduating = max((found.start() for found in _GRADUATING.finditer(before)), default=-1)
    return last > graduating


def _near_graduating(text: str, wanted: re.Pattern[str], strict: bool = False) -> bool:
    """Say whether `wanted` is in the text near a word about graduating (see `states_year`).

    With `strict`, a date for applying or starting never counts, not even in a sentence that is also
    about graduating.
    """
    before, covered = "", 0
    for part in re.split(r"\n+|(?<=[a-z\d)][.!?;])\s+(?=[A-Z])", text):
        if not part.strip():
            continue
        about_it = _GRADUATING.search(part) is not None
        near = covered > 0 or _GRADUATING.search(before) is not None
        cleaned = _COPYRIGHT.sub(" ", part)
        for found in wanted.finditer(cleaned):
            another = _is_another_date(cleaned, found.start(), strict)
            if about_it and not (strict and another):
                return True
            if near and not another and not _COMPANY_NEWS.search(part):
                return True
        covered = max(covered - 1, 0)
        if about_it and len(part) < 80 and not part.rstrip().endswith((".", "!", "?")):
            covered = _HEADING_LINES
        before = part
    return False


def _day(value: object) -> date | None:
    """Return a saved date (ISO text in the database), or None."""
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


_CODES = r"(?:GBP|EUR|CHF|CAD|AUD|SEK|DKK|NOK|PLN|INR)"
_DOLLAR_CODES = r"(?:CAD|AUD|NZD|SGD|HKD)"
_NUMBER = r"\d(?:[\d.,]*\d)?[kK]?"  # not the full stop behind it
_AMOUNT = rf"\$[ \t]?{_NUMBER}(?:\s{{0,2}}(?:-|\u2013|\u2014|to)\s{{0,2}}\$?[ \t]?{_NUMBER})?"
_OTHER_MONEY = re.compile(
    rf"(?:[\u00a3\u20ac]|\b(?:CA|C|A|AU|S)\$|\b{_CODES}\b)[ \t]?\d"
    rf"|\d[kK]?[ \t]?(?:[\u00a3\u20ac]|{_CODES}\b)"
)
_OTHER_DOLLARS = re.compile(
    rf"\b{_DOLLAR_CODES}[ \t]?{_AMOUNT}|(?i:\bcurrency:?\s){_DOLLAR_CODES}\s{{1,2}}{_AMOUNT}"
    rf"|{_AMOUNT}[ \t]?(?:\([ \t]?)?{_DOLLAR_CODES}\b"
)
_DOLLARS = re.compile(r"(?<![A-Za-z])\$\s?\d|\bUS\$|\bUSD\b")
#: "CAD" is also the software of every mechanical engineer: "CAD experience", "SolidWorks, CAD".
_CAD_SOFTWARE = re.compile(
    r"(?<!\d{3} )(?<!\d\.\d\d )(?<!\d[kK] )\bCAD"
    r"(?=[ \t]*/(?![ \t]*(?:year|yr|annum|hour|hr|month|week|day)\b)|[- \t]+"
    r"(?:based|experience|software|skills?|design\w*|model\w*|tools?"
    r"|packages?|systems?|programs?|drawings?|files?|work|proficiency|knowledge|engineers?"
    r"|drafting|data|and|or)\b)|(?<=[A-Za-z], )CAD\b(?![ \t]*\$?[ \t]?\d)|(?<=[A-Za-z]/)CAD\b"
)
#: What a company raised or sells says nothing about pay: "a $50M Series B", "\u20ac20 million".
_COMPANY_SUMS = re.compile(
    r"(?:\b(?:US|CA|C|A|AU|S))?[$\u00a3\u20ac]\s?\d[\d.,]*\s?(?:[MB]|mm|bn|[mb]illion|trillion)\b"
    r"|\b(?:USD|GBP|EUR|CAD|AUD)\s?\d[\d.,]*\s?(?:[MB]|mm|bn|[mb]illion|trillion)\b",
    re.I,
)


def pays_other_money(text: str | None) -> bool:
    """Say whether a posting gives amounts in pounds, euros and so on, and none in US dollars.

    A model copies "\u00a350,000" into the field for dollars, which hid a job in London that pays
    more than the lowest pay asked for (CH-371). Nothing is converted: the pay counts as not known.
    """
    text = _COMPANY_SUMS.sub(" ", _CAD_SOFTWARE.sub(" ", text or ""))
    if _OTHER_DOLLARS.search(text):  # "$85,000 - $95,000 CAD"
        return not _DOLLARS.search(_OTHER_DOLLARS.sub(" ", text))
    return bool(_OTHER_MONEY.search(text)) and not _DOLLARS.search(text)


def believable_facts(fields: Mapping[str, Any], text: str | None = None) -> dict[str, Any]:
    """Return a copy of a posting's saved facts with misread pay and dates set to None.

    With the posting's `text`, also pay that is in another currency.
    """
    facts = dict(fields)
    if pays_other_money(text):
        facts.update(salary_min_usd=None, salary_max_usd=None)
    if not believable_pay(facts.get("salary_min_usd"), facts.get("salary_max_usd")):
        facts.update(salary_min_usd=None, salary_max_usd=None)
    elif facts.get("salary_max_usd") == 0:
        facts["salary_max_usd"] = None
    window = _day(facts.get("graduation_earliest")), _day(facts.get("graduation_latest"))
    if not believable_window(*window):
        facts.update(graduation_earliest=None, graduation_latest=None)
    return facts
