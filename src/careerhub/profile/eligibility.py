"""What the user is eligible for: their highest degree, graduation date, and work authorization.

Used by the eligibility filters (CH-113). Degree level is read from the free text of the
`education` entries ("BS CS", "M.S. Physics", "Bachelor of Arts"). If the level can't be told, it is
`None` and no job is filtered on it. In-progress degrees count as held, because the user can apply
to jobs that require the degree they are about to finish.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from careerhub.profile.extract import EducationFact
from careerhub.profile.models import Preferences, ProfileDoc

DEGREE_ORDER = ("none", "associate", "bachelor", "master", "phd")
_TOKENS = {
    "phd": {"phd", "doctor", "doctorate", "doctoral", "dphil", "edd"},
    "master": set(
        "master masters ms msc ma mba meng mfa mphil msw mscs mtech mcs mph mpp mpa macc mres "
        "sm mald".split()
    ),
    "bachelor": set(
        "bachelor bachelors baccalaureate bs bsc ba beng bse bfa sb ab bba bsba btech bscs bsee "
        "bsme bsce bas bcom bmus barch bsn bed".split()
    ),
    "associate": {"associate", "associates", "aa", "aas"},
}
#: Master's degrees whose letters also mean something else, so capitals and neighbours decide:
#: not "Pre-Med", "Med Tech" or "March 2027", and not the department in "B.S. MSE". "BSE MSE" counts
#: as two degrees: read too low, it would hide master's jobs (CH-303).
_MIXED = re.compile(
    r"(?<![-\w])M(?:\.\s?(?i:arch|ed)|Arch|ARCH|Ed|ED)\b(?!\.?\s*\d)"
    r"|(?<![(\w])(?i:m\.\s?s\.\s?e|mse)\b"
)
_DEPARTMENT = re.compile(
    r"(?i)\b(?:bachelor(?:'?s)?(?:\s+degree)?(?:\s+of\s+\w+)?|b\.?\s?(?:s\.?\s?c?|a|eng)"
    r"|b\.?\s?s\.?\s?e(?=\.?\s+in\b))\.?\s+(?:in\s+)?mse\b"
)
#: The same in capitals: "PRE MED", "MED TECH", "MED SCHOOL".
_MEDICAL = re.compile(r"\bPRE\s+MED\b|\bMED(?=\s+(?:TECH|SCHOOL|LAB|SCI))")

#: "B. S.", "M. Sc." and "Ph. D." are "BS", "MSc" and "PhD".
_SPACED = re.compile(r"\b(ph|[a-z])\.\s+(?=(?:[a-z]|sc|tech|eng|com|arch|ed|phil)\b)")
#: Schooling that is no degree, so not being able to read its level says nothing.
_NO_DEGREE = re.compile(
    r"(?i)\b(?:high school|secondary school|ged|certificate|certification|exchange|study abroad"
    r"|visiting|summer|bootcamp|non-degree)\b"
    # a minor listed on its own, but not "Economics, minor in Art", which names a degree first
    r"|^\s*(?:(?:undergraduate|academic)\s+)?minor\b"
    r"|^(?!.*\b(?:with|and|plus)\b)[^,;:(&+]*\bminor\s*$"
)


@dataclass(frozen=True)
class Eligibility:
    """The facts the eligibility filters compare a job against."""

    highest_degree: str | None = None
    graduation: date | None = None
    #: From preferences.yaml: "us_citizen", "work_authorized", or "needs_sponsorship".
    work_authorization: str | None = None
    #: Country codes where the user can already work; None when `work_rights` is not set (CH-122).
    work_rights: tuple[str, ...] | None = None


def degree_level(text: str) -> str | None:
    """Return "associate", "bachelor", "master", or "phd" for a degree description, else None."""
    joined = _SPACED.sub(r"\1", text.lower()).replace(".", "")
    words = set(re.sub(r"[^a-z\s]", " ", joined.replace("'", "")).split())
    if _MIXED.search(_MEDICAL.sub("", _DEPARTMENT.sub("", text))):
        words.add("master")
    for level in ("phd", "master", "bachelor", "associate"):  # highest first
        if words & _TOKENS[level]:
            return level
    return None


_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
            ("spring",),
            ("fall", "autumn"),
        ),
        start=1,
    )
    for name in names
}
_SEASON_MONTH = {13: 5, 14: 12}  # Spring is May, Fall is December
_WHEN = re.compile(r"(?:\b([A-Za-z]{3,9})\.?\s+)?\b((?:19|20)\d{2})\b(?:-(\d{2})\b)?")


def has_graduated(graduation: date | None, today: date) -> bool:
    """Say whether the month of a graduation is over on `today`. Only its month is known."""
    return graduation is not None and (graduation.year, graduation.month) < (
        today.year,
        today.month,
    )


def parse_graduation(text: str | None) -> date | None:
    """Read a graduation date such as "May 2027", "2027-05", "Spring 2027" or a date range.

    Returns the first of the month (Spring is May, Fall is December). In a range like
    "Aug. 2023 -- May 2027 (Expected)" the end counts. Text without a year gives None, and so
    does a year with no month (we won't guess one).
    """
    found = _WHEN.findall(text or "")
    if not found or re.search(r"(?i)[-–—]\s*(present|current|now|ongoing)\b", text or ""):
        return None  # "Aug 2023 - Present" gives a start, not a graduation
    word, year, month_digits = found[-1]  # the end of a range is the last date written
    month = None
    if month_digits and 1 <= int(month_digits) <= 12:
        month = int(month_digits)
    elif word:
        number = _MONTHS.get(word.lower())
        month = _SEASON_MONTH.get(number or 0, number)
    return date(int(year), month, 1) if month is not None else None


def education_level(entry: EducationFact) -> str | None:
    """Return the degree level of an accepted education fact (its words first, then its level)."""
    level = degree_level(entry.degree or "")
    if level is None and entry.level and entry.level.strip().lower() in DEGREE_ORDER[1:]:
        level = entry.level.strip().lower()
    return level


def rank(level: str | None) -> int:
    """Order degree levels (unknown ranks as -1)."""
    return DEGREE_ORDER.index(level) if level in DEGREE_ORDER else -1


#: Words that people leave out of a school's name.
_LEFT_OUT = frozenset(("the", "university", "univ", "college", "of", "at"))


def same_school(one: str, other: str) -> bool:
    """Say whether two school names are the same but for capitals and spaces, or one is short.

    "Tufts" is Tufts University (CH-355). "Boston College" isn't Boston University: only a name
    without any such word is taken for a short one.
    """
    a, b = one.casefold().split(), other.casefold().split()
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    is_short = bool(short) and not _LEFT_OUT & set(short)
    return is_short and short == [word for word in long if word not in _LEFT_OUT]


def _same_degree(
    entry: tuple[str, date | None], school: str, when: date | None, alone: bool
) -> bool:
    """Say whether an entry (school, graduation) and a resume's degree are the same one.

    Without both dates, only when the entry is `alone` at its school in `profile.md`.
    """
    name, graduation = entry
    if not same_school(name, school):
        return False
    if graduation is None or when is None:
        return alone
    return (graduation.year, graduation.month) == (when.year, when.month)


def eligibility_from(
    doc: ProfileDoc,
    preferences: Preferences | None,
    extra_education: Sequence[EducationFact] | None = None,
) -> Eligibility:
    """Work out the user's eligibility from `profile.md`, preferences, and accepted resume facts.

    A degree whose level can't be read may be the highest one. Then the highest is unknown, and no
    job is filtered for its degree: "BBA Finance" beside "Associate of Arts" used to make an
    associate of a senior and hide every new-grad job (CH-284).
    """
    best: str | None = None
    graduation: date | None = None
    unread: list[tuple[str, date | None]] = []  # (school, graduation)
    for entry in doc.education:
        level = degree_level(entry.degree)
        if level is None and not _NO_DEGREE.search(entry.degree):
            unread.append((entry.school, entry.graduation))
        elif rank(level) > rank(best):
            best, graduation = level, entry.graduation
        elif (
            level == best
            and entry.graduation
            and (graduation is None or entry.graduation > graduation)
        ):
            graduation = entry.graduation
    typed = graduation is not None
    # Accepted resume facts: profile.md wins, so they only raise the level or fill a missing date.
    # Among themselves the latest date counts, in whatever order the resume lists them (CH-355).
    for fact in extra_education or []:
        level, when = education_level(fact), parse_graduation(fact.graduation)
        # The resume may word a degree clearly that profile.md doesn't, unless it is one that
        # profile.md has too.
        here = [
            e
            for e in doc.education
            if same_school(e.school, fact.school) and not _NO_DEGREE.search(e.degree)
        ]
        if level is not None and level not in {degree_level(e.degree) for e in here}:
            same = [e for e in unread if _same_degree(e, fact.school, when, alone=len(here) == 1)]
            unread = [e for e in unread if e not in same]
            when = next((d for _, d in same if d), when)  # profile.md's date wins
        if level is None and best in (None, "associate"):
            if not _NO_DEGREE.search(f"{fact.degree or ''} {fact.school}"):
                unread.append((fact.school, when))
        elif rank(level) > rank(best):
            best, graduation, typed = level, when, False
        elif level == best and when and not typed and (graduation is None or when > graduation):
            graduation = when
    if unread and best != "phd":
        best = None
        dates = [when for _, when in unread]
        known = [d for d in (*dates, graduation) if d is not None]
        graduation = None if None in dates else max(known)
    authorization = preferences.work_authorization if preferences else None
    return Eligibility(best, graduation, authorization, work_rights_of(preferences))


def work_rights_of(preferences: Preferences | None) -> tuple[str, ...] | None:
    """Return the countries where the user can already work, or None when that isn't known."""
    if preferences is None:
        return None
    rights = set(preferences.work_rights)
    if preferences.work_authorization in ("us_citizen", "work_authorized"):
        rights.add("US")
    return tuple(sorted(rights)) or None
