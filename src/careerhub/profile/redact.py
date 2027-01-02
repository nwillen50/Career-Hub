"""Remove contact details, home addresses, and the user's name from text before it reaches a model.

Every Personal-tier prompt that includes the user's own words (profile, resume, and later the
profile-extraction step) goes through `personal_text`, so the paths can't drift apart. The model
never needs the name or a way to contact the user, so both are replaced with placeholders.

The text is normalized first (Unicode NFKC, invisible characters removed, odd dashes made plain) so
that "Zoë" written with a combining accent, a name split by a soft hyphen, or a phone number with
en dashes cannot slip past the patterns. Patterns are written to run in linear time: they start
only at the beginning of a token, and `personal_text` cuts absurdly long input first.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence

from careerhub.profile.addresses_abroad import redact_address_abroad

#: Longer input is cut before redaction (callers cut much shorter afterwards), bounding the work.
MAX_INPUT_CHARS = 100_000
_INVISIBLE = re.compile("[\ufffe­​-‏⁠﻿]")
_DASHES = re.compile("[‐-―−﹘﹣－]")

_SCHEME = re.compile(r"\b(?:mailto|tel):", re.IGNORECASE)
# The local part may not start in the middle of a token, which keeps the scan linear.
_EMAIL = re.compile(r"(?<![\w.+'’-])[\w.+'’-]+@[\w-]+(?:\.[\w-]+)+")
# "jsample7@ example.edu" and "jsample7 @example.edu", as a PDF may space them. A space before the
# "@" needs a username with a digit, dot, or underscore: "Intern @Example.com" is a job.
_SPACED_EMAIL = re.compile(
    r"(?<![\w.+-])(?:[\w.+-]+@\s|(?=[\w+-]*[\d._])[\w.+-]+[ \t]@)[\w-]+(?:\.[\w-]+)+"
    r"|(?<![\w.+-])[\w.+-]+\s*[(\[]\s*at\s*[)\]]\s*[\w-]+(?:\.[\w-]+)+",  # "jane [at] example.com"
    re.IGNORECASE,
)
_URL = re.compile(r"(?:h(?:tt|xx)ps?://|www\.)\S+", re.IGNORECASE)
# A web address with no "https://": a domain ending in a suffix, with an optional path.
_TLD = (
    r"co\.uk|org\.uk|ac\.uk|com\.au|co\.nz|co\.jp|com\.br|co\.in|"
    r"com|org|net|io|dev|edu|me|ai|co|xyz|app|page|tech|us|uk|ly|info|biz|site|online|blog|cloud|"
    r"design|work|space|link|gg|cc|tv|fm|ws|ca|de|fr|in|au|nz|"
    r"eu|ch|nl|es|se|pl|ie|studio"
)
# "name at example dot com", "name (at) example (dot) com", "name [at] example [dot] com". Words
# also say "Intern at NVIDIA. Dot product kernels" and "at Microsoft dot NET team" (CH-363).
_DOT = (
    r"(?:\(dot\)|\[dot\]|\s(?!(?-i:dot (?:NET|Net)[ \t]+\w))dot\s\s*"
    r"(?!(?:product|plot|matrix|file|blot|chart|array)s?\b))"
)
_SPOKEN_EMAIL = re.compile(
    rf"(?<![\w.+-])[\w.+-]+\s*(?:\(at\)|\[at\]|\sat\s)\s*[\w-]+(?:\s*{_DOT}\s*[\w-]+)+(?!\w)",
    re.IGNORECASE,
)
_BARE_DOMAIN = re.compile(rf"(?<![\w.-])(?:[\w-]+\.)+(?:{_TLD})\b(?:/\S*)?", re.IGNORECASE)
#: "github.com/" at the end of a narrow column, and the username on the next line (CH-385).
_BROKEN_ACCOUNT = re.compile(
    r"\b((?:github|gitlab|linkedin)\.com/(?:in/)?)[ \t]*\n[ \t]*"
    r"(?!(?:experience|education|skills|projects|summary|objective|profile|publications|awards|honors"
    r"|activities|leadership|languages|interests|certifications|research|work|employment|contact"
    r"|coursework|about)\b)(?=[\w-]{2,39}/?[ \t]*(?:\n|$))",
    re.I,
)
#: Tech names that look like web addresses and must stay (skills lists).
_NOT_LINKS = frozenset(
    {"asp.net", "vb.net", "ado.net", "ml.net", "socket.io", "deeplearning.ai"}
    | {"node.js", "next.js", "vue.js"}
    # Employers and courses often written in lowercase; with a capital any name is kept.
    | {"fast.ai", "draw.io", "fly.io", "booking.com", "monday.com", "crypto.com", "character.ai"}
    | {"scale.ai", "c3.ai", "x.ai", "together.ai"}
)
#: "Booking.com" and "Character.AI" are employers. A personal site is all lowercase, or has a path,
#: or holds the user's name (CH-313).
_EMPLOYER = re.compile(r"[A-Z][\w-]*\.[A-Za-z]{2,6}")
_OWN_SITE = re.compile(r"\b(?:portfolio|website|web|site|blog|homepage)\W{0,4}$", re.IGNORECASE)
#: A missing space, not a site in India: "B.S.in Computer Science".
_DEGREE_IN = re.compile(r"(?:[A-Z][a-z]?\.)+in", re.IGNORECASE)
# A phone number: optional country code, then 3-3-4 digits (or 3 digits in parentheses).
# "617 - 555 - 0142" and "(617)  555-0142" count; "256 / 512 / 1024" (layer sizes) does not.
# "CS 101 001 2023" is a course, its section (0 or 1 first, as no phone has), and a year.
# But "Boston, MA 617 555 2014" and "TEL 617 555 2014" are phone numbers.
_NO_PLACE_BEFORE = (
    r"(?<!\b(?:A[KLRZ]|C[AOT]|D[CE]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEINOST]|N[CDEHJMVY]|O[HKR]|PA|RI"
    r"|S[CD]|T[NX]|UT|V[AT]|W[AIVY])[ \t])(?<!TEL[ \t])(?<!ELL[ \t])(?<!ONE[ \t])(?<!ILE[ \t])"
)
_COURSE_ROW = (
    r"(?!\d{3}[ \t]+[01]\d\d[ \t]+(?:19|20)\d\d(?!\d))"
    r"(?!(?:(?<=\b[A-Z]{2}[ \t])|(?<=\b[A-Z]{3}[ \t])|(?<=\b[A-Z]{4}[ \t]))"
    + _NO_PLACE_BEFORE
    + r"\d{3}[ \t]+\d{3}[ \t]+20[12]\d(?!\d))"  # "MATH 221 301 2024"
)
_GAP = r"(?:[ \t]{0,2}[.\u2022\u00b7-]{1,2}[ \t]{0,2}|[ \t]{2,3}|[\s./-]?)"
_PHONE = re.compile(
    rf"(?<!\d)(?:\+\d{{1,3}}{_GAP})?{_COURSE_ROW}(?:\([ ]?\d{{3}}[ ]?\)|\d{{3}}){_GAP}"
    rf"\d{{3}}{_GAP}\d{{4}}(?!\d)"
)
# An international number written with country code and groups, like "+44 (0)20 7946 0958" or
# "+33 1 42 68 53 00" (the area code can be one digit).
_INTERNATIONAL = re.compile(
    # "0091 98765 43210": 00 is dialed for the +, and with fewer digits it may be a course number.
    r"(?<![\w+.])(?:\+|00(?=[1-9]\d{0,2}[ .-])(?=[1-9](?:[ .-]?\d){10}))"
    r"\d{1,3}(?:[\s.-]?\(0\))?[\s.-]{0,3}\(?\d{1,4}\)?(?:[\s.-]{0,3}\d{2,4}){2,5}(?!\d)"
)
# "50000-60000 users", "20000-50000 reads per cell": round numbers are a range, not a phone number.
_NO_RANGE = r"(?!\d+000[ ]?-[ ]?\d+000(?!\d))"
# "Mobile: 98765 43210" and "(11) 98765-4321": other countries' groups need a label or brackets.
_LABELLED_PHONE = re.compile(
    r"(?i)\b((?:tele)?phone|mobile|tel|cell|whatsapp)\b\.?"
    r"(?:[ \t]?(?:no|num|number)\b\.?)?[ \t]{0,3}[:#][ \t]{0,3}"
    r"(?!(?:19|20)\d\d[ ]?-[ ]?(?:19|20)\d\d)"  # "Mobile: 2022-2024" is work on phones
    rf"{_NO_RANGE}"
    r"\+?[(\d][\d ().-]{6,18}\d(?!\d)"
)
# As numbers are written in India: "Ph: 98765 43210", "Mobile 98765-43210", "Mob No. 9876543210".
# ("pH" is chemistry.)
_LABELLED_MOBILE = re.compile(
    r"\b((?i:(?:tele)?phone|mobile|mob|tel|cell|whatsapp|contact)|Ph|PH|ph)\b\.?"
    r"(?:[ \t]?(?i:no|num|number)\b\.?)?[ \t]{0,3}[:#-]?[ \t]{0,3}"
    rf"{_NO_RANGE}"
    r"(?:\+?\d{1,3}[ -])?\d{5}[ -]?\d{5}(?!\d)"
)
_BRACKETED = re.compile(r"(?<!\w)\(\d{2,3}\)[ ]?\d{4,5}-\d{4}(?!\d)")
# A UK-style national number ("07911 123456") and digits typed one by one ("6 1 7 5 5 5 0 1 4 2").
_NATIONAL = re.compile(r"(?<!\d)0\d{3,4}\s\d{5,6}(?!\d)")
# A national number with its leading 0 in groups: "020 7946 0958", "01 42 68 53 00" (10 or 11
# digits, the same separator every time, so a range of dates does not count).
_TRUNK = re.compile(
    r"(?<![\w.,/+-])(?=\(?(?:\d\)?[ .-]?){10,11}(?![ .-]?\d))"
    r"(?!0\d{3}[ \t]+\d\d[ \t]+(?:19|20)\d\d(?!\d))"  # "COMP 0015 01 2023": course, section, year
    r"(?:\(0\d{1,4}\)[ ]?\d{2,8}(?:[ -]\d{2,4}){0,4}|0\d{1,4}([ .-])\d{2,8}(?:\1\d{2,4}){0,4}"
    r"|0\d{9,10})(?![ .-]?\d)"  # to the last digit: "05-20-2024 10 weeks" is a date
)
# The same separator every time: "4.0 4.0 3.9 3.9 3.8" is a row of GPAs.
_SPACED_DIGITS = re.compile(r"(?<!\d)\d([\s.-])(?:\d\1){7,}\d(?!\d)")
_UNIT = r"(?:,?\s*(?i:apt|unit|suite|ste|#)\.?\s*[\w-]+)?"
# A home address: a number, capitalized words, then a street-type word; or a state and ZIP code.
_STREET = re.compile(
    r"\b\d{1,6}[A-Za-z]?\s+(?:[A-Z][\w.'-]*\s+){1,4}"
    r"(?i:street|st|avenue|ave|road|rd|boulevard|blvd|drive|dr|lane|ln|court|ct|way|place|pl|"
    r"terrace|ter|circle|cir|highway|hwy|parkway|pkwy)\b\.?" + _UNIT
)
# "42 Dr. Martin Luther King Jr. Blvd". So many words after a year are a line of a resume.
_LONG_STREET = re.compile(
    r"\b(?!(?:19|20)\d\d\b)\d{1,6}[A-Za-z]?[ \t]+(?:[A-Z][\w.'-]*[ \t]+){5,6}"
    r"(?i:street|st|avenue|ave|road|rd|boulevard|blvd|drive|dr|lane|ln|parkway|pkwy)\b\.?" + _UNIT
)
# "9 Harvard Square". Square is also an employer and a statistics word, so this one stays on a
# single line, never starts from a year ("2024 Software Engineer, Square"), and skips
# "95 Chi Square tests".
_SQUARE = re.compile(
    r"\b(?!(?:19|20)\d\d\b)\d{1,6}[A-Za-z]?[ \t]+(?!(?:Chi|Latin|Least|R)\b)"
    r"(?:[A-Z][\w.'-]*[ \t]+){1,3}(?i:square|sq|plaza)\b\.?" + _UNIT
)
# A numbered street: "350 5th Avenue", "200 W 42nd St". "Place" and "Way" are left out, so an award
# ("2024 1st Place") stays.
_NUMBERED_STREET = re.compile(
    r"\b\d{1,6}[A-Za-z]?\s+(?:(?:[NSEW]|[NS][EW]|north|south|east|west)\.?\s+)?"
    r"\d{1,3}(?:st|nd|rd|th)\s+"
    r"(?:street|st|avenue|ave|road|rd|boulevard|blvd|drive|dr|lane|ln|terrace)\b\.?" + _UNIT,
    re.IGNORECASE,
)
# The same with no capitals ("12 main street"), only for words that rarely mean anything else.
_LOWER_STREET = re.compile(
    r"\b\d{1,6}[a-z]?\s+(?!wall street)(?:[a-z]+\s+){1,2}"
    r"(?:street|avenue|ave|boulevard|blvd|parkway|pkwy)\b\.?" + _UNIT
)
# "123 Broadway Apt 4B" and "221 Avenue B", which have no street-type word at the end.
_NO_TYPE_STREET = re.compile(
    r"\b(?!(?:19|20)\d\d\b)\d{1,5}[ \t]+"
    r"(?:(?:[NSEW]\.?[ \t]+)?Broadway\b(?=[ \t]*(?:,|\n|$|#|(?i:apt|unit|suite|ste|fl)\b))"
    r"|Avenue[ \t]+[A-Z]\b(?!\.))" + _UNIT
)
_PO_BOX = re.compile(r"\bP\.?[ ]?O\.?[ ]+Box[ ]+\d+\b", re.IGNORECASE)
# "77 Fox Run, Cambridge, MA" but not "a 10 Mile Run" or "5 Feedback Loops": the city must follow.
_RARE_STREET = re.compile(
    r"\b(?!(?:19|20)\d\d\b)\d{1,6}[ \t]+(?:[A-Z][\w'-]*[ \t]+){1,3}"
    r"(?:Trail|Trl|Loop|Run|Row|Crescent|Path|Square)\b"
    r"(?=,?[ \t]*(?:\n[ \t]*)?[A-Z][\w. ]{1,30},?[ \t]+(?:[A-Z]{2}\b|\d{5}\b))"
)
# "12 main st" and "12 oak dr, boston": the short words only where the address part ends.
_LOWER_SHORT_STREET = re.compile(
    r"\b\d{1,6}[ \t]+(?:(?!(?:per|an?|the|my|each|of|in|for)\b)[a-z]+[ \t]+){1,2}"
    r"(?:st|rd|dr|ln|ct)\b\.?(?=[ \t]*(?:,|\n|$))"
)
#: A prize, not a place to live: "2025 Regional Hackathon First Place".
_PRIZE = re.compile(r"\b(?:first|second|third|1st|2nd|3rd|\d{1,2}th)\s+place\b", re.IGNORECASE)
# Work that reads like a street: "2023 Supreme Court Intern", "2022 United Way Volunteer".
_NOT_A_STREET = re.compile(
    r"\b(?:(?:supreme|district|circuit|superior|appeals|federal|moot)\s+court|united\s+way"
    r"|(?:google|food|blood|toy|flash|coat|book|clothing|can|donation|membership)\s+drive)$",
    re.IGNORECASE,
)
_YEAR_FIRST = re.compile(r"(?:19|20)\d\d\s")
# A state and its ZIP code. Each state's codes start with one digit, which tells "MA 02134" from a
# course such as "CS 18000" or "MA 16100".
_STATES = (
    "CT MA ME NH NJ RI VT PR VI AE|DE NY PA|DC MD NC SC VA WV|AL FL GA MS TN AA|IN KY MI OH|"
    "IA MN MT ND SD WI|IL KS MO NE|AR LA OK TX|AZ CO ID NM NV UT WY|AK CA HI OR WA GU AS MP AP"
)  # AE, AA and AP are military addresses
_STATE_CODES = frozenset(re.findall("[A-Z]{2}", _STATES))
#: "4501 El Camino Real, Palo Alto, CA 94306": a street without a word such as "Street" before a
#: city, a state and a ZIP code. Not after a year: "2024 Palo Alto Networks, Santa Clara, CA 95054".
_STREET_OF_CITY = re.compile(
    r"(?m)(?:(?<=^)|(?<=[|,:\u2022] )|(?<=[|,:\u2022]))(?!(?:19|20)\d\d\b)\d{1,6}[A-Za-z]?[ \t]+"
    r"(?:[A-Z][\w.'-]*[ \t]+){0,4}"
    r"(?!(?:Company|Co|Inc|Corp|Corporation|LLC|Ltd|Labs?|Laboratory|Robotics|Fitness|Systems|Group"
    r"|Technologies|Technology|Networks|Software|Partners|Capital|Bank|Studios?|Media|Energy|Health"
    r"|Hospital|University|College|Institute|School|Academy|Foundation|Motors|Foods|Engineering)\b)"
    r"[A-Z][\w.'-]*(?=,[ \t]*[A-Z][\w.'-]*(?:[ \t]+[A-Z][\w.'-]*){0,3},[ \t]*[A-Z]{2}[ \t]+\d{5}\b)"
)
_STATE_ZIP = re.compile(
    r"\b(?:"
    + "|".join(
        rf"(?:{states.replace(' ', '|')}),?\s+{digit}\d{{4}}"
        for digit, states in enumerate(_STATES.split("|"))
    )
    + r"|TX\s+885\d\d|NY\s+(?:005|063)\d\d"  # a few codes that break the rule
    r")(?:-\d{4})?\b"
)


_STATE_NAMES = (
    "Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida|Georgia|"
    "Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|"
    "Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|"
    "New Mexico|New York|North Carolina|North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|"
    "Rhode Island|South Carolina|South Dakota|Tennessee|Texas|Utah|Vermont|Virginia|Washington|"
    "West Virginia|Wisconsin|Wyoming|D\\.C\\."
)
_STATE_NAME_ZIP = re.compile(  # but not "University of Texas, 52000 students"
    rf"\b(?i:{_STATE_NAMES}),?[ \t]+\d{{5}}(?:-\d{{4}})?\b(?=[ \t]*(?:,|\n|$|\||U\.?S|United))"
)


#: Removes other people's names from a text (see `contact_names.contact_remover`).
Hide = Callable[[str], str]


def normalize(text: str) -> str:
    """Make text comparable: NFKC, no invisible characters, one kind of dash."""
    text = unicodedata.normalize("NFKC", text)
    return _DASHES.sub("-", _INVISIBLE.sub("", text))


def _link_or_keep(match: re.Match[str], own: Sequence[str] = ()) -> str:
    """Return the placeholder, or the words when they are a tool or an employer, not a site."""
    found = match.group(0)
    if found.lower().partition("/")[0] in _NOT_LINKS or _DEGREE_IN.fullmatch(found):
        return found
    stem = plain_word(found.partition(".")[0])
    # "Portfolio: Thecodingowl.com", or a site beside your email, is yours.
    line = match.string[: match.start()].rpartition("\n")[2]
    line += match.string[match.start() :].partition("\n")[0]
    if "[email]" in line or _OWN_SITE.search(match.string[: match.start()][-24:]):
        return "[link]"
    if _EMPLOYER.fullmatch(found) and not any(part in stem for part in own):
        return found
    return "[link]"


def _phone_or_keep(match: re.Match[str]) -> str:
    """Return the placeholder, or the digits when they are layer sizes ("256 512 1024") or a count.

    An international number has 8 digits or more: "+100000 users" is not one.
    """
    found = match.group(0)
    groups = [int(g) for g in re.findall(r"\d+", found)]
    sizes = len(groups) >= 3 and all(g >= 16 and g & (g - 1) == 0 for g in groups[-2:])
    if sizes or (found.startswith("+") and len(re.findall(r"\d", found)) < 8):
        return found
    return "[phone]"


#: A subject code ("HIST ") that is no state, and what a transcript prints after a course's title.
_COURSE_BEFORE = re.compile(rf"\b[A-Z]{{2,5}}[ \t]{_NO_PLACE_BEFORE}$")
#: A bare letter isn't enough: after "MAYA CHEN 456 Maple Road B" it is the apartment.
_CREDITS_AFTER = re.compile(r"[ \t|]+(?:\d{1,2}\.\d{1,3}\b|\([A-DF][+-]?\))")


def _address_or_keep(match: re.Match[str]) -> str:
    """Return the placeholder, or the words themselves when they only look like a street.

    After a year, a line break, "Wall Street" or "Jane Street" means a resume entry ("Summer 2023
    Intern", then "St. Jude Children's Hospital" on the next line), not a house number and its
    street.
    """
    found = match.group(0)
    decimal = re.search(r"\d[./]$", match.string[: match.start()][-2:])
    if re.match(r"\d+[A-Za-z]?[ \t]*\n", found) and (decimal or found.count("\n") > 1):
        return found  # "GPA 3.87", then "Experience" and "Jane Street" on lines of their own
    if _PRIZE.search(found) or _NOT_A_STREET.search(found):
        return found
    before, after = match.string[: match.start()][-7:], match.string[match.end() :][:20]
    # "MATH 221 Linear Algebra Dr. Smith" is a course; "2024 Research Assistant Dr. Lee" is work.
    # A word must follow: "JANE SAMPLE 456 Maple Dr, Austin" is an address.
    course = re.search(r"\b[A-Z]{2,5}[ \t]$", before) and re.match(r"\d{3}\b", found)
    course = course and re.match(r"\s+\w", after)
    if course and re.search(r"\s(?:dr|ct|pl|way|place)\.?$", found, re.I):
        return found
    # "HIST 2100 The Silk Road 3.0 A", but not "Boston, MA 2100 Silk Road": credits or a (grade)
    # must follow, and a state can't stand before it (CH-348).
    if _COURSE_BEFORE.search(before) and re.match(r"\d{3,4}[A-Z]?[ \t]", found):
        if "\n" not in found and _CREDITS_AFTER.match(after):
            return found
    if _YEAR_FIRST.match(found) and found.endswith("Dr.") and re.match(r"\s+[A-Z]", after):
        return found
    if re.search(r"\n\s*(?:drive|way|place|court|dr)\.?$", found, re.I):  # a new line's first word
        return found
    if re.search(r"\sdrive$", found, re.I) and re.match(
        r"\s+(?:system|train|team|coach)", after, re.I
    ):
        return found
    if _YEAR_FIRST.match(found) and "\n" in found:
        return found
    # "2025 Jane Street, Intern" is a job there; "2040 Jane Street, Pittsburgh, PA 15203" is a home.
    home = re.match(r",[^\n]{1,40}\b\d{5}\b", match.string[match.end() :][:50])
    home = home or re.search(r"\bat\s$", before)  # "I live at 2040 Jane Street"
    if _YEAR_FIRST.match(found) and found.endswith(("Wall Street", "Jane Street")) and not home:
        return found
    return "[address]"


def redact_address(text: str) -> str:
    """Remove street addresses and state-plus-ZIP endings."""
    text = redact_address_abroad(text)
    text = _PO_BOX.sub("[address]", text)
    for pattern in (
        *(
            _LONG_STREET,
            _NUMBERED_STREET,
            _STREET,
            _SQUARE,
            _LOWER_STREET,
            _RARE_STREET,
            _LOWER_SHORT_STREET,
        ),
        *(_STREET_OF_CITY, _NO_TYPE_STREET, _STATE_ZIP, _STATE_NAME_ZIP),
    ):
        text = pattern.sub(_address_or_keep, text)
    return text


# --- Transcripts: identity numbers and birth dates (CH-109) --------------------------------------
_SSN = re.compile(r"(?<!\d)\d{3}[- ]\d{2}[- ]\d{4}(?!\d)")
_ID_LABEL = (
    r"(?:(?:(?:student|university|campus|school|college|national|employee)\s+)?"
    r"(?:id(?:entification)?|sid|uid|ufid|eid|uin|cwid|nuid|puid|buid"
    r"|ssn|social security)(?:\s*(?:no\.?|number|#|code))?"
    r"|student\s+(?:number|no\.?)|banner(?:\s+id)?)"  # "Student Number: 123456", "Banner: 900123"
)
# The value may be hidden in part ("***-**-6789") or written in groups ("900 12 3456").
_LABELLED_ID = re.compile(
    rf"(?i)\b({_ID_LABEL})\s*[:#|]?\s*(?:"
    r"[A-Za-z]?\d{2,4}(?: \d{2,4}(?![\w.,/-])){1,3}"  # only short groups: "900123456 2023 Fall"
    r"|(?:[*\u2022x]{2,}[ -]?){0,3}[A-Za-z]{0,3}[\w-]*\d[\w-]*)"
)
_MASKED_SSN = re.compile(r"(?i)[*\u2022x]{3}[- ]?[*\u2022x]{2}[- ]?\d{4}(?!\d)")
_DATE = (
    r"(?:\d{1,2}[/.\- ]\d{1,2}[/.\- ]\d{2,4}|\d{4}[/.\-]\d{1,2}[/.\-]\d{1,2}"
    r"|\d{1,2}(?:st|nd|rd|th)?(?:\s+of)?[\s/.\-]*[A-Za-z]{3,9}\.?,?[\s/.\-]*(?:\d{4}|\d{2})"
    r"|[A-Za-z]{3,9}\.?[\s/.\-]*\d{1,2}(?:st|nd|rd|th)?,?[\s/.\-]*\d{4})"
)
# "Born", "DOB" and "birthday" are other things too ("Born-Oppenheimer", New York's DOB, a birthday
# app), so before the date there may only be signs and format words ("MM/DD/YYYY"), a colon, or one
# of a few words ("DOB and place of birth", "Born in Boston on", "Birthday was", "Born Monday").
_LABELLED_DOB = re.compile(
    # Not the "[birth date]" that stands for one already: the next date is another ("Graduation").
    r"(?i)(?<!\[)\b(?!(?:date\s+of\s+birth|birth\s*date|birthday|d\.?o\.?b\.?|born)\s*:\s*"
    r"\[birth date\])(?:(date\s+of\s+birth|birth\s*date)\b\.?(?:(?!\[birth date\])[^\d.!?]){0,30}?"
    r"|(birthday|d\.?o\.?b\.?|born)\b\.?(?:\s{0,3}[(\[][^)\]\d]{0,20}[)\]])?"
    r"(?:(?:[^\w.!?]|\b(?:mm?|dd?|yy(?:yy)?)\b){0,30}"
    r"|\s{0,9}:[^\d.!?]{0,30}?"
    # "DOB/Gender:", but not "Birthday & Anniversary App: React"
    r"|\s{0,9}(?:[/&]|and\b)[^\d.!?:]{0,20}\b(?:birth|sex|gender|age|nationality|citizenship)\b"
    r"[^\d.!?]{0,30}?"
    r"|(?<=born)\s{1,9}(?:at|and|abroad)\b[^\d.!?]{0,30}?"
    r"|\s{1,9}(?:in|on|is|was|of|(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b"
    rf"[^\d.!?]{{0,30}}?)){_DATE}"
)
#: Labels that mean only a birth date, so part of one is enough ("Birthdate: 03/14", "Born: 2004").
_PART_OF_DOB = re.compile(
    r"(?i)\b(date\s+of\s+birth|birth\s*date|d\.?o\.?b\.?|year\s+of\s+birth|born)\s{0,3}:\s{0,3}"
    r"(?:\d{1,2}[/.-]\d{1,2}(?!\d)|[A-Za-z]{3,9}\.?[\s-]\d{1,2}(?!\d)|\d{1,2}[\s-][A-Za-z]{3,9}\b"
    r"|(?:19|20)\d\d\b)"
)
_DOB_ABROAD = re.compile(
    r"(?i)\b(geburtsdatum|geboren\s+am|date\s+de\s+naissance|n\u00e9e?\s+le|fecha\s+de\s+nacimiento"
    rf"|data\s+di\s+nascita|data\s+de\s+nascimento)\s{{0,3}}:?\s{{0,3}}{_DATE}"
)
_USERNAME = re.compile(
    r"(?i)\b(net\s?id|uniqname|user\s?name|login(?:\s+id)?)"
    r"(?:\s{0,3}[:#]\s{0,3}\S{2,40}|[ \t]{1,3}(?=\S{0,39}\d)[\w.-]{3,40})"  # "NetID mlq23"
)
#: An ID on a resume or a pasted page (CH-374). Stricter than a transcript's: "Face ID 2" and
#: "student number 1" are no IDs.
_OWN_ID = re.compile(
    r"(?i)\b((?:student|university|campus|college|national|employee|applicant|candidate|passport|visa"
    r"|sevis|alien(?: registration)?|driver['\u2019]?s?\s+licen[cs]e)\s{0,3}"
    r"(?:id(?:entification)?(?:\s+(?:no\.?|number))?|no\.?|number|#))\s{0,3}(?:[:#]\s{0,3}|(?=[\w-]{0,4}\d{5}))"
    r"(?=[\w-]{0,20}\d{3})[A-Za-z]{0,4}-?\d[\w-]{3,24}"
)
#: "* 14 March 2004" alone on a line, as the moderncv template writes a birth date.
#: Not "* Python 3" above "2019", and not an award's date: the year is before 2012.
_STAR_DOB = re.compile(
    r"(?m)^[ \t]*[*\u2217\u22c6][ \t]*(?:\d{1,2}(?:st|nd|rd|th)?[ \t]+"
    r"(?:jan|feb|mar|apr|may|june?|july?|aug|sept?|oct|nov|dec)[a-z]*\.?,?|(?:january|february|march|april|may|june|july|august|september"
    r"|october|november|december)[ \t]+\d{1,2},?|\d{1,2}[./-]\d{1,2}[./-])[ \t]*"
    r"(?:19\d\d|200\d|201[01])[ \t]*$",
    re.I,
)
_BORN_YEAR = re.compile(r"(?i)\bborn\s+(?:in\s+)?(?:19|20)\d{2}\b")
# An unlabelled ID: 7 or more digits, with an optional letter prefix, standing alone.
_LONG_NUMBER = re.compile(r"(?<![\w])[A-Za-z]?\d{7,}(?![\w])")


def redact_identity_numbers(text: str) -> str:
    """Remove ID numbers, birth dates, SSN-shaped numbers, and addresses (for transcripts)."""
    text = normalize(text).replace("\u00b7", ".")  # a middle dot is a date separator too
    text = re.sub(r"[ \t]{3,}", "   ", text)  # long runs of spaces make the ID pattern slow
    text = _under_headings(text)
    text = _USERNAME.sub(lambda m: f"{m.group(1)}: [id]", text)
    text = _LABELLED_ID.sub(_id_or_keep, text)
    text = _redact_birth_and_ssn(text)
    text = _LONG_NUMBER.sub("[id]", text)
    return redact_address(text)


_BIRTH_HEADING = re.compile(r"(?i)\b(?:date of birth|birth\s*date|d\.?o\.?b\.?)(?!\w)")
_PRIVATE_HEADING = re.compile(rf"(?i)(?:{_ID_LABEL}|{_BIRTH_HEADING.pattern[4:]})")


#: What stands in a private column: an ID of four digits or more, or a date. Not "4.00" or "120",
#: which belong to the next table when nothing in the text says that one began.
_PRIVATE_CELL = re.compile(
    rf"(?i)(?=(?:.*\d){{4}})(?=\S*\d)[\w*\u2022-]+(?: \d+)*|{_DATE}"
    r"|\d{1,2}[/-]\w{2,3}|[a-z]{3}-\d{1,2}"
)
#: The user was born before 2020: a later date in the line is of a degree or a term.
_AFTER_BIRTH = re.compile(r"20[2-9]\d$")


def _under_headings(text: str) -> str:
    """Remove what stands under "Student ID" and "Date of Birth" in a table (CH-342).

    A Word table is read as "a | b" lines. A PDF loses its columns, so there the birth date is
    looked for in the line below the headings.
    """
    lines = text.split("\n")
    original = tuple(lines)
    private: set[int] = set()  # the columns under a private heading, `width` cells to a row
    width = 0
    for number, line in enumerate(lines):
        cells = re.split(r" \|(?: |$)", line)  # an empty last cell leaves "a | b |"
        headings = {i for i, cell in enumerate(cells) if _PRIVATE_HEADING.fullmatch(cell.strip())}
        has_digit = re.search(r"\d", line) is not None
        if private and len(cells) == width and has_digit:
            lines[number] = " | ".join(
                "[id]" if i in private and _PRIVATE_CELL.fullmatch(cell.strip()) else cell
                for i, cell in enumerate(cells)
            )
            continue
        # A row without a digit is a heading, also that of the next table ("Course | Grade").
        private = headings if len(cells) > 1 and not has_digit else set()
        width = len(cells)
        above = original[number - 1] if number else ""
        if _BIRTH_HEADING.search(above) and not re.search(r"[\d:|]", above):
            lines[number] = re.sub(
                rf"(?<![\w*-]){_DATE}",  # not from the end of an ID: "N4105 05/18/2004"
                lambda m: m[0] if _AFTER_BIRTH.search(m[0]) else "[birth date]",
                line,
            )
    return "\n".join(lines)


_COURSE_ID = re.compile(r"(?i)\b(?:course|class|section)[ \t]{1,2}$")


def _id_or_keep(match: re.Match[str]) -> str:
    """Return the placeholder, or the words for Idaho and course codes ("Boise, ID 2019")."""
    label = match.group(1).strip()
    if _COURSE_ID.search(match.string[: match.start()][-10:]):  # "Course ID: CS101" (CH-348)
        return match.group(0)
    if label == "ID" and re.fullmatch(r"ID[\s|]+\d{1,4}", match.group(0)):
        return match.group(0)
    return f"{label}: [id]"


def _redact_birth_and_ssn(text: str) -> str:
    """Remove labelled birth dates, which many resumes abroad carry, and SSN-shaped numbers."""
    text = _LABELLED_DOB.sub(lambda m: f"{m.group(1) or m.group(2)}: [birth date]", text)
    text = _DOB_ABROAD.sub(lambda m: f"{m.group(1)}: [birth date]", text)
    text = _PART_OF_DOB.sub(lambda m: f"{m.group(1)}: [birth date]", text)
    text = _STAR_DOB.sub("[birth date]", text)
    text = _BORN_YEAR.sub("born: [birth date]", text)
    return _SSN.sub("[id]", _MASKED_SSN.sub("[id]", text))


def transcript_text(
    text: str, name: str, aliases: Sequence[str] = (), hide: Hide | None = None
) -> str:
    """Prepare a transcript for a model: identity numbers and address, then contacts and name."""
    return personal_text(redact_identity_numbers(text[:MAX_INPUT_CHARS]), name, aliases, hide)


def redact_contacts(text: str, own: Sequence[str] = ()) -> str:
    """Remove email addresses, web addresses (with or without https://), and phone numbers.

    `own` are parts of the user's name: a site that holds one is theirs, not an employer's.
    """
    text = normalize(text)
    text = _emails(_SCHEME.sub(" ", text))
    text = _BROKEN_ACCOUNT.sub(r"\1", text)
    text = _URL.sub("[link]", text)
    text = _BARE_DOMAIN.sub(lambda m: _link_or_keep(m, own), text)
    return _phones(text)


def redact_emails_and_phones(text: str) -> str:
    """Remove only email addresses and phone numbers, for a page that isn't about the user."""
    return _phones(_emails(normalize(text)))


#: A person's page on LinkedIn, whoever it belongs to. "linkedin.com/company/acme" is no person.
_PROFILE_LINK = re.compile(
    r"(?:https?://)?(?<![\w-])(?:[a-z]{2,3}\.)?linkedin\.com/(?:in|pub)/[^\s<>()\[\]\"',;]+",
    re.IGNORECASE,
)


#: Who to write to, and a name of two or three words.
_TO_WRITE_TO = (
    r"(?i:\b(?:contact|email|e-mail|call|write(?: to)?|reach(?: out)?(?: to)?"
    r"|questions(?: to)?|ask for|(?:send|submit|forward)(?:[ \t]+\w+){1,5}[ \t]+to"
    r"|recruiter|hiring manager|talent partner)\b)(?:[ \t]*[:,-])?[ \t]+"
    r"(?i:(?:(?:our|the|your|is|recruiter|recruiting|hiring|talent|technical|senior|lead|campus"
    r"|manager|partner)[,:]?[ \t]+){0,5})"
)
_CAPITALIZED = r"[A-Z\u00c0-\u017d][\w'\u2019-]{0,20}\.?"
_A_NAME = rf"{_CAPITALIZED}(?:[ \t]+{_CAPITALIZED}){{1,2}}"
_PERSON_TO_WRITE_TO = re.compile(
    rf"({_TO_WRITE_TO}){_A_NAME}"
    rf"(?=(?:,[ \t]{_CAPITALIZED}(?:[ \t]{_CAPITALIZED}){{0,3}})?\s{{0,2}}[,:(|-]?\s{{0,2}}"
    r"(?:(?:at|on|via|by)[ \t]+)?(?:e?mail[ \t]+)?\[(?:email|phone|link)\])"
)
_PERSON_WITH_EMAIL = re.compile(rf"\b{_A_NAME}(?=[ \t]\(\[email\]\))")


def redact_public_contacts(text: str) -> str:
    """Remove a recruiter's email, phone, profile link, and a name standing beside one (CH-374).

    Recruiters' names in public postings are Personal (PRD), and a posting may go to a model that
    trains on what it reads. A name on its own can't be told from a product's, so it stays.
    """
    text = redact_profile_links(redact_emails_and_phones(text))
    return _PERSON_WITH_EMAIL.sub("[contact]", _PERSON_TO_WRITE_TO.sub(r"\1[contact]", text))


def redact_own_numbers(text: str) -> str:
    """Remove birth dates, SSNs, and ID numbers that say what they are ("Passport No: ...")."""
    return _OWN_ID.sub(r"\1: [id]", _redact_birth_and_ssn(text))


def redact_profile_links(text: str) -> str:
    """Replace links to people's LinkedIn profiles, whose address holds their name (CH-348)."""
    return _PROFILE_LINK.sub("[link]", text)


def _emails(text: str) -> str:
    for pattern in (_EMAIL, _SPACED_EMAIL, _SPOKEN_EMAIL):
        text = pattern.sub("[email]", text)
    return text


def _phones(text: str) -> str:
    text = _LABELLED_PHONE.sub(lambda m: f"{m.group(1)}: [phone]", text)
    text = _LABELLED_MOBILE.sub(lambda m: f"{m.group(1)}: [phone]", text)
    for pattern in (_PHONE, _INTERNATIONAL, _NATIONAL, _TRUNK, _BRACKETED, _SPACED_DIGITS):
        text = pattern.sub(_phone_or_keep, text)
    return text


#: Letters Unicode doesn't split into a plain letter and an accent, and how people type them.
_PLAIN = {"\u0142": "l", "\u00f8": "o", "\u0111": "d", "\u00f0": "d", "\u0131": "i"}
_PLAIN |= {"\u00df": "ss", "\u00e6": "ae", "\u0153": "oe", "\u00fe": "th"}


def _plain(ch: str) -> str:
    """Return a letter without its accent, in lowercase ("\u00e9" is "e")."""
    ch = ch.lower()
    return _PLAIN.get(ch) or unicodedata.normalize("NFD", ch)[:1]


#: Letters often typed as two: "M\u00fcller" and "Mueller", "\u00c5gren" and "Aagren".
_SPELLED = {"\u00e4": "ae", "\u00f6": "oe", "\u00fc": "ue", "\u00f8": "oe", "\u00e5": "aa"}


def plain_word(word: str) -> str:
    """Return a word in lowercase, without accents, for comparing names."""
    return "".join(_plain(ch) for ch in word if ch not in _APOSTROPHES)


def plain_words(text: str) -> set[str]:
    """Return every word of `text` for comparing: "M\u00fcller" is "muller" and "mueller"."""
    words = re.findall(rf"\w[\w{_APOSTROPHES}]*", normalize(text))
    spelled = ("".join(_SPELLED.get(ch.lower(), ch) for ch in word) for word in words)
    return {plain_word(w) for w in (*words, *spelled)} | {
        plain_word(w) for w in re.findall(r"[^\W_]+", normalize(text))
    }


def _accented_forms() -> dict[str, str]:
    """Map each plain letter to the accented letters that are written for it."""
    forms: dict[str, str] = {}
    for ch in map(chr, [*range(0xC0, 0x250), *range(0x1E00, 0x1F00)]):
        if ch.isalpha() and "a" <= _plain(ch) <= "z":
            forms[_plain(ch)] = forms.get(_plain(ch), "") + ch
    return forms


_ACCENTED = _accented_forms()


#: The apostrophe of "O'Brien" as a keyboard, a word processor, and a Hawaiian name write it.
_APOSTROPHES = "'\u2018\u2019\u02bb\u02bc`"
#: What stands around the parts of a name: "Sample, Jane", 'Nicholas "Nick" Willen', "@jsample".
_AROUND = ' ,;()[]"\u201c\u201d@'
#: From here on (Chinese, Japanese, Korean) a letter has no accents, and a name may be two letters.
_NO_ACCENTS = "\u2e80"


def _letter_pattern(ch: str) -> str:
    """Match one letter of a name with or without its accent, or damaged by a wrong encoding.

    The user may be "Jos\u00e9" in one file and "Jose" in another (CH-230). A file read in the wrong
    encoding turns an accented letter into one to five odd characters, the first not ASCII or (after
    `normalize`) a digit.
    """
    if ch in _APOSTROPHES:
        return rf"[{_APOSTROPHES}]?\s?"  # "O'Brien", "O\u2019Brien", "OBrien", "O Brien"
    if ch >= _NO_ACCENTS:
        return re.escape(ch)
    if ch.isascii():
        return f"[{ch}{_ACCENTED[ch.lower()]}]" if ch.lower() in _ACCENTED else re.escape(ch)
    if not ch.isalpha():
        return re.escape(ch)
    plain = _plain(ch)
    if not "a" <= plain[:1] <= "z":  # Cyrillic, Greek, Arabic...: digits are never its letters
        return f"[{re.escape(ch)}{re.escape(plain)}]"
    same = f"[{plain}{_ACCENTED.get(plain, '')}]" if len(plain) == 1 else re.escape(plain)
    if ch.lower() in _SPELLED:  # "M\u00fcller" is also written "Mueller"
        same = f"(?:{_SPELLED[ch.lower()]}|{same})"
    return rf"(?:{re.escape(ch)}|{same}|[^\x00-\x7f].{{0,4}}?|\d)"


def _capital(ch: str) -> str:
    """Match a letter only as a capital, with or without its accent."""
    plain = _plain(ch)[:1]
    if not "a" <= plain <= "z":
        return re.escape(ch.upper())
    return f"[{plain.upper()}{''.join(c for c in _ACCENTED.get(plain, '') if c.isupper())}]"


def _letters_pattern(part: str) -> str:
    """Match `part` even when its letters are spread out ("W I L L E N" or "W.I.L.L.E.N")."""
    letters = []
    rest = part
    while rest:  # "Mueller" also matches "M\u00fcller"
        short = "".join(ch for ch, two in _SPELLED.items() if two == rest[:2].lower())
        size = 2 if short else 1
        one = r"[\s.\-]?".join(_letter_pattern(ch) for ch in rest[:size])
        letters.append(f"(?:{one}|[{short}])" if short else one)
        rest = rest[size:]
    if not part.isalpha() or len(part) > 20:
        return "".join(letters)
    # Whole or spread out in full: "Ana" is not in "an A/B test", nor "Avery" in "a very fast".
    forms = ["".join(letters), r"[\s.\-]".join(letters)]
    if len(part) > 4:  # and broken at the end of a line: "Ave-\\nry"
        forms.append(r"(?:-\s*\n\s*)?".join(letters))
    if len(part) > 2:  # small capitals, as a PDF gives them: "W ILLEN"
        forms.append(f"(?-i:{_capital(part[0])} {''.join(map(_capital, part[1:]))})")
    return f"(?:{'|'.join(forms)})"


def remove_name(text: str, name: str, aliases: Sequence[str] = ()) -> str:
    """Replace the name, each part of it, and any aliases with `[name]`.

    Parts are split on spaces and hyphens. Matches whole words only (the name "Ann" leaves
    "Annual" alone), ignoring case, accents (left out, added, or damaged), and letter spacing.
    A part shorter than 3 letters ("Wu") is removed only next to a longer part of the name
    ("Wu, Wei"). Aliases are nicknames and handles listed in `profile.md`; one of 2 letters ("TJ")
    is removed only when written with the same capitals.
    """
    text = normalize(text)
    name = normalize(name)
    pieces = [p for p in re.split(rf"[\s\-{re.escape(_AROUND)}]+", name) if p]
    # A username may have been typed as a whole address: "github.com/jsample".
    known = [a.rstrip("/ ").rpartition("/")[2].strip(_AROUND) for a in map(normalize, aliases)]
    long_parts = {
        p for p in [name.strip(), *pieces, *known] if len(p) >= (2 if p >= _NO_ACCENTS else 3)
    }
    short_parts = {p for p in pieces if len(p) < 3 and p.isalpha()}
    for short in short_parts:  # "Wu, Wei" and "Wei Wu"
        for long in sorted({p for p in pieces if len(p) >= 3}, key=len, reverse=True):
            both = rf"(?:{_letters_pattern(short)}[,\s]+{_letters_pattern(long)}|"
            both += rf"{_letters_pattern(long)}[,\s]+{_letters_pattern(short)})"
            text = re.sub(rf"(?<!\w){both}(?!\w)", "[name]", text, flags=re.IGNORECASE)
    if len(pieces) >= 2:  # "Wu, Li" and "Li Wu", even when every part is short
        forward = r"[,\s\-]+".join(_letters_pattern(p) for p in pieces)
        backward = r"[,\s\-]+".join(_letters_pattern(p) for p in reversed(pieces))
        for order in (forward, backward):
            text = re.sub(rf"(?<!\w)(?:{order})(?!\w)", "[name]", text, flags=re.IGNORECASE)
        if all(
            p >= _NO_ACCENTS for p in pieces
        ):  # a resume writes "\u674e \u4f1f" without the space
            for turned in (pieces, pieces[::-1]):
                together = r"[,\s\-]*".join(_letters_pattern(p) for p in turned)
                text = re.sub(together, "[name]", text)
    for one, two in zip(pieces, pieces[1:], strict=False):  # "Nicholas Wil len", as a PDF spaces it
        if len(two) >= 4 and len(one) >= 3 and (one + two).isalpha() and one < _NO_ACCENTS:
            loose = (
                r"[ .\-]?".join(map(_letter_pattern, part))
                if len(part) >= 4
                else _letters_pattern(part)
                for part in (one, two)
            )
            between = r"[,\s]+(?:(?-i:[A-Z])\.?\s+)?"  # "Nicholas J. Wil len"
            text = re.sub(
                rf"(?<!\w){between.join(loose)}(?!\w)", "[name]", text, flags=re.IGNORECASE
            )
    for part in sorted(long_parts, key=len, reverse=True):
        whole = rf"(?<!\w){_letters_pattern(part)}(?!\w)"
        if part >= _NO_ACCENTS:  # these scripts put no spaces between words
            whole = _letters_pattern(part)
        if part.lower() in ("april", "may", "june", "august"):  # "May 2024" is a date
            whole += r"(?!\s+(?:\d{1,2},?\s+)?(?:19|20)\d\d)"
        text = re.sub(whole, "[name]", text, flags=re.IGNORECASE)
    for nickname in known:
        if len(nickname) == 2:
            text = re.sub(rf"(?<!\w){re.escape(nickname)}(?!\w)", "[name]", text)
    text = _remove_handles(text, [plain_word(p) for p in pieces if len(plain_word(p)) > 1])
    return re.sub(r"\[name\](?:\s+\[name\])+", "[name]", text)  # "Nick Willen" -> one marker


#: What stands before a username: "GitHub: jsample", "@jsample", "/jsample".
_HANDLE_LABEL = (
    r"((?:\b(?:github|gitlab|linkedin|twitter|instagram|kaggle|handle|user(?:name)?)\b\s{0,2}[:|]"
    r"\s{0,2}|[@/])?)"
)


def remove_usernames(text: str, name: str, aliases: Sequence[str] = ()) -> str:
    """Remove usernames from a page that isn't about the user: listed ones, and any made of `name`.

    A listed one may also be a word ("Nick", "rivers"), so it needs a sign that it is a username:
    "@", "/", or a label such as "GitHub:" (CH-348).
    """
    for alias in map(normalize, aliases):
        handle = alias.rstrip("/ ").rpartition("/")[2].strip(_AROUND)
        if len(handle) > 1 and " " not in handle:
            text = re.sub(
                rf"{_HANDLE_LABEL}(?<!\w){re.escape(handle)}(?![\w-])",
                lambda m: f"{m[1]}[name]" if m[1] else m[0],
                text,
                flags=re.IGNORECASE,
            )
    pieces = [plain_word(p) for p in re.split(rf"[\s\-{re.escape(_AROUND)}]+", normalize(name))]
    return _remove_handles(text, [p for p in pieces if len(p) > 1], ours=False)


def _remove_handles(text: str, parts: Sequence[str], ours: bool = True) -> str:
    """Remove usernames made of the name: "janesample99", "jane_sample", "JSample" (CH-313).

    A short one may be a word ("drivers" for D. Rivers, "Lima" for Li Ma), so it needs a digit, a
    dot or underscore, capitals as in a name, or a label such as "GitHub:". In a text that isn't
    `ours`, a long one needs one too, or small letters: "Samsung" isn't Sam Sung (CH-348).
    """
    if len(parts) < 2 or not all(p.isascii() for p in (parts[0], parts[-1])):
        return text
    first, last = re.escape(parts[0]), re.escape(parts[-1])
    letter = r"[^\W\d_]"
    both = rf"{first}[._-]?{last}|{last}[._-]?{first}"
    if len(parts[0] + parts[-1]) >= 7:
        alone = rf"(?<!{letter})(?:{both})\d*(?!{letter})"
        if ours:
            text = re.sub(alone, "[name]", text, flags=re.I)
        else:
            text = re.sub(rf"(?<![\w.-])(?:{both})\d*(?![\w-]|\.\w)", "[name]", text)
    initial = first[0]
    short = rf"{both}|{initial}[._]?{last}"
    split = rf"{first}[._]{last}|{last}[._]{first}|{initial}[._]{last}"
    capitals = rf"(?-i:(?:{initial.upper()}|{first.capitalize()}){last.capitalize()})"
    whole = rf"(?<!{letter}){_HANDLE_LABEL}(?:({short})\d*|{split}|{capitals})(?!{letter})"

    def handle(found: re.Match[str]) -> str:
        word = found[0][len(found[1]) :]
        sure = found[1] or not word.isalpha() or re.match(rf"{capitals}\Z", word)
        return f"{found[1]}[name]" if sure else found[0]

    return re.sub(whole, handle, text, flags=re.IGNORECASE)


#: Words between a first and a last name: "Jane Q. Sample", "Jane Quinn Sample".
_MIDDLE = (
    r"(?:(?:(?-i:[A-Z\u00c0-\u017d])[\w'\u2019-]{0,20}\.?|[\"\u201c(']\w{2,20}[\"\u201d)']|de|la|del|van|von|der|den|dos|da|di|bin|al)"
    r"[ \t]+){0,3}"
)


def remove_in_a_row(text: str, words: Sequence[str], marker: str = "[name]") -> str:
    """Replace a name of several words where it is written in full, in this order."""
    parts = [part for word in words for part in word.split("-") if part]
    whole = r"[\s-]+".join(_letters_pattern(part) for part in parts)
    return re.sub(rf"(?<!\w){whole}(?!\w)", marker, normalize(text), flags=re.IGNORECASE)


def remove_first_and_last(text: str, first: str, last: str, marker: str = "[name]") -> str:
    """Replace "First Last", with middle names, and "Last, First"."""
    one, two = (
        r"[\s-]+".join(_letters_pattern(part) for part in name.split("-") if part)
        for name in (first, last)
    )
    whole = rf"{one}[\s-]+{_MIDDLE}{two}"
    if len(last) > 1:  # "R, Julia" is two skills, not the contact "Julia R." (CH-348)
        whole += rf"|{two},\s{{0,3}}{one}"

    def named(found: re.Match[str]) -> str:
        # "Boston, MA, Austin, TX" doesn't hold the contact Austin Ma.
        state = found[0][:2] in _STATE_CODES and found[0][2:3] == "," and not found[0].isupper()
        if state and re.search(r",\s{0,3}$", found.string[: found.start()][-4:]):
            return found[0]
        # "I will work remotely" is not the contact Will Work, but "ask will young" is a person.
        verb = first.lower() in ("will", "may") and last.lower() in _EVERYDAY
        if not (verb and found[0].islower()):
            return marker
        person = _PERSON_BEFORE.search(found.string[: found.start()][-12:])
        return marker if person or _PERSON_AFTER.match(found.string[found.end() :]) else found[0]

    return re.sub(rf"(?<!\w)(?:{whole})(?!\w)", named, normalize(text), flags=re.IGNORECASE)


_PERSON_BEFORE = re.compile(
    r"\b(?:ask|tell|told|did|does|email|message|met|with|from)\s$", re.IGNORECASE
)
_PERSON_AFTER = re.compile(
    r"['\u2019]s\b|\s(?:said|says|told|mentioned|referred|works|knows)\b", re.IGNORECASE
)
#: Last names that are also what someone may do: "will work", "may price".
_EVERYDAY = frozenset(
    "will work may mark grace hope joy rich long young king price best good short park chance page "
    "day love wise strong small banks fields rivers woods stone".split()
)


def personal_text(
    text: str, name: str, aliases: Sequence[str] = (), hide: Hide | None = None
) -> str:
    """Prepare the user's own text for a Personal-tier prompt.

    Order: normalize and cut to a safe length, then birth dates and ID numbers, addresses and
    contacts, then the name. `hide` removes the names of the user's contacts. It goes after the
    user's whole name and address, which may hold one ("48 Grace Hill Road"), and before the single
    parts of the user's name, or "Maya Lindqvist" would be left as "[name] Lindqvist" (CH-324).
    """
    text = redact_own_numbers(normalize(text)[:MAX_INPUT_CHARS])
    own = [p for p in map(plain_word, [*name.split(), *aliases]) if len(p) > 2]
    text = redact_contacts(redact_address(text), own)
    text = _remove_with_middle_name(text, name)
    return remove_name(hide(text) if hide else text, name, aliases)


#: What a transcript may print after "Last, First" that is no middle name.
_AFTER_A_NAME = (
    r"(?:freshman|sophomore|junior|senior|undergraduate|graduate|undeclared|major|minor|class|fall"
    r"|spring|summer|winter|resume|transcript|portfolio|\w*(?:ics|logy|ing|science|sciences|history"
    r"|english|philosophy|chemistry|business|finance|law|arts|music|nursing|studies))\b"
)


def _remove_with_middle_name(text: str, name: str) -> str:
    """Remove the whole name where a document adds a middle name the profile lacks (CH-319).

    "Jane Quinn Sample" on a resume, and "Sample, Jane Quinn" at the end of a transcript's line.
    """
    words = [w.strip(_AROUND) for w in normalize(name).replace(",", " ").split()]
    if len(words) < 2 or min(len(words[0]), len(words[-1])) < 2:
        return text
    first, last = (words[-1], words[0]) if "," in name else (words[0], words[-1])
    ending = rf"(?<!\w){_letters_pattern(last)},\s?{_letters_pattern(first)}"
    # One space only (a wider gap starts another column), and not a class year or a major.
    ending += rf" (?!{_AFTER_A_NAME})(?-i:[A-Z\u00c0-\u017d])[\w'\u2019-]{{0,20}}\.?"
    ending += r"(?=[ \t]*$|[ \t]{2,}|[ \t](?:page|student|id|sid|dob|date|ssn|birth)\b)"
    text = re.sub(ending, "[name]", text, flags=re.IGNORECASE | re.MULTILINE)
    text = remove_in_a_row(text, [first, last])  # "Jane Sample Portfolio Jane Sample"
    return remove_first_and_last(text, first, last)


_MARKER = re.compile(r"\[(?:name|contact|link|email|phone|address|id|birth date)\]")


def has_marker(text: str) -> bool:
    """Say whether `text` holds a word that stands for something removed, such as "[name]"."""
    return _MARKER.search(text) is not None
