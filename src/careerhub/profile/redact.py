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
from collections.abc import Sequence
from functools import lru_cache
from itertools import pairwise

#: Longer input is cut before redaction (callers cut much shorter afterwards), bounding the work.
MAX_INPUT_CHARS = 100_000
_INVISIBLE = re.compile("[­​-‏⁠﻿]")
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
# "name at example dot com", "name (at) example (dot) com", "name [at] example [dot] com".
_SPOKEN_EMAIL = re.compile(
    r"(?<![\w.+-])[\w.+-]+\s*(?:\(at\)|\[at\]|\sat\s)\s*[\w-]+"
    r"(?:\s*(?:\(dot\)|\[dot\]|\sdot\s)\s*[\w-]+)+(?![\w])",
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
_BARE_DOMAIN = re.compile(rf"(?<![\w.-])(?:[\w-]+\.)+(?:{_TLD})\b(?:/\S*)?", re.IGNORECASE)
#: Tech names that look like web addresses and must stay (skills lists).
_NOT_LINKS = frozenset(
    {"asp.net", "vb.net", "ado.net", "ml.net", "socket.io", "deeplearning.ai"}
    | {"node.js", "next.js", "vue.js"}
)
# A phone number: optional country code, then 3-3-4 digits (or 3 digits in parentheses).
# "617 - 555 - 0142" and "(617)  555-0142" count; "256 / 512 / 1024" (layer sizes) does not.
# "CS 101 001 2023" is a course, its section (0 or 1 first, as no phone has), and a year.
_COURSE_ROW = r"(?!\d{3}[ \t]+[01]\d\d[ \t]+(?:19|20)\d\d(?!\d))"
_GAP = r"(?:[ \t]{0,2}[.-]{1,2}[ \t]{0,2}|[ \t]{2,3}|[\s./-]?)"
_PHONE = re.compile(
    rf"(?<!\d)(?:\+\d{{1,3}}{_GAP})?{_COURSE_ROW}(?:\(\d{{3}}\)|\d{{3}}){_GAP}"
    rf"\d{{3}}{_GAP}\d{{4}}(?!\d)"
)
# An international number written with country code and groups, like "+44 (0)20 7946 0958" or
# "+33 1 42 68 53 00" (the area code can be one digit).
_INTERNATIONAL = re.compile(
    r"(?<!\w)\+\d{1,3}(?:[\s.-]?\(0\))?[\s.-]{0,3}\(?\d{1,4}\)?(?:[\s.-]{0,3}\d{2,4}){2,5}(?!\d)"
)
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
_UNIT = r"(?:,?\s*(?i:apt|unit|suite|ste|#)\s*[\w-]+)?"
# A home address: a number, capitalized words, then a street-type word; or a state and ZIP code.
_STREET = re.compile(
    r"\b\d{1,6}[A-Za-z]?\s+(?:[A-Z][\w.'-]*\s+){1,4}"
    r"(?i:street|st|avenue|ave|road|rd|boulevard|blvd|drive|dr|lane|ln|court|ct|way|place|pl|"
    r"terrace|ter|circle|cir|highway|hwy|parkway|pkwy)\b\.?" + _UNIT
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
#: A prize, not a place to live: "2025 Regional Hackathon First Place".
_PRIZE = re.compile(r"\b(?:first|second|third|1st|2nd|3rd|\d{1,2}th)\s+place\b", re.IGNORECASE)
# Work that reads like a street: "2023 Supreme Court Intern", "2022 United Way Volunteer".
_NOT_A_STREET = re.compile(
    r"\b(?:(?:supreme|district|circuit|superior|appeals|federal|moot)\s+court|united\s+way"
    r"|(?:google|food|blood|toy|flash)\s+drive)$",
    re.IGNORECASE,
)
_YEAR_FIRST = re.compile(r"(?:19|20)\d\d\s")
# A state and its ZIP code. Each state's codes start with one digit, which tells "MA 02134" from a
# course such as "CS 18000" or "MA 16100".
_STATES = (
    "CT MA ME NH NJ RI VT PR VI AE|DE NY PA|DC MD NC SC VA WV|AL FL GA MS TN AA|IN KY MI OH|"
    "IA MN MT ND SD WI|IL KS MO NE|AR LA OK TX|AZ CO ID NM NV UT WY|AK CA HI OR WA GU AS MP AP"
)  # AE, AA and AP are military addresses
_STATE_ZIP = re.compile(
    r"\b(?:"
    + "|".join(
        rf"(?:{states.replace(' ', '|')})\s+{digit}\d{{4}}"
        for digit, states in enumerate(_STATES.split("|"))
    )
    + r"|TX\s+885\d\d|NY\s+(?:005|063)\d\d"  # a few codes that break the rule
    r")(?:-\d{4})?\b"
)


def normalize(text: str) -> str:
    """Make text comparable: NFKC, no invisible characters, one kind of dash."""
    text = unicodedata.normalize("NFKC", text)
    return _DASHES.sub("-", _INVISIBLE.sub("", text))


def _link_or_keep(match: re.Match[str]) -> str:
    return match.group(0) if match.group(0).lower().partition("/")[0] in _NOT_LINKS else "[link]"


def _address_or_keep(match: re.Match[str]) -> str:
    """Return the placeholder, or the words themselves when they only look like a street.

    After a year, a line break or "Wall Street" means a resume entry ("Summer 2023 Intern", then
    "St. Jude Children's Hospital" on the next line), not a house number and its street.
    """
    found = match.group(0)
    if _PRIZE.search(found) or _NOT_A_STREET.search(found):
        return found
    if _YEAR_FIRST.match(found) and ("\n" in found or found.endswith("Wall Street")):
        return found
    return "[address]"


def redact_address(text: str) -> str:
    """Remove street addresses and state-plus-ZIP endings."""
    for pattern in (_NUMBERED_STREET, _STREET, _SQUARE, _LOWER_STREET, _STATE_ZIP):
        text = pattern.sub(_address_or_keep, text)
    return text


# --- Transcripts: identity numbers and birth dates (CH-109) --------------------------------------
_SSN = re.compile(r"(?<!\d)\d{3}[- ]\d{2}[- ]\d{4}(?!\d)")
_ID_LABEL = (
    r"(?:(?:(?:student|university|campus|school|college|national|employee)\s+)?"
    r"(?:id(?:entification)?|sid|uid|ssn|social security)(?:\s*(?:no\.?|number|#|code))?"
    r"|student\s+(?:number|no\.?)|banner(?:\s+id)?)"  # "Student Number: 123456", "Banner: 900123"
)
# The value may be hidden in part ("***-**-6789") or written in groups ("900 12 3456").
_LABELLED_ID = re.compile(
    rf"(?i)\b({_ID_LABEL})\s*[:#]?\s*(?:"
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
    r"(?i)\b(?:(date\s+of\s+birth|birth\s*date)\b\.?[^\d.!?]{0,30}?"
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
_BORN_YEAR = re.compile(r"(?i)\bborn\s+(?:in\s+)?(?:19|20)\d{2}\b")
# An unlabelled ID: 7 or more digits, with an optional letter prefix, standing alone.
_LONG_NUMBER = re.compile(r"(?<![\w])[A-Za-z]?\d{7,}(?![\w])")


def redact_identity_numbers(text: str) -> str:
    """Remove ID numbers, birth dates, SSN-shaped numbers, and addresses (for transcripts)."""
    text = normalize(text).replace("\u00b7", ".")  # a middle dot is a date separator too
    text = _LABELLED_ID.sub(lambda m: f"{m.group(1).strip()}: [id]", text)
    text = _redact_birth_and_ssn(text)
    text = _LONG_NUMBER.sub("[id]", text)
    return redact_address(text)


def _redact_birth_and_ssn(text: str) -> str:
    """Remove labelled birth dates, which many resumes abroad carry, and SSN-shaped numbers."""
    text = _LABELLED_DOB.sub(lambda m: f"{m.group(1) or m.group(2)}: [birth date]", text)
    text = _BORN_YEAR.sub("born: [birth date]", text)
    return _SSN.sub("[id]", _MASKED_SSN.sub("[id]", text))


def transcript_text(text: str, name: str, aliases: Sequence[str] = ()) -> str:
    """Prepare a transcript for a model: identity numbers and address, then contacts and name."""
    return personal_text(redact_identity_numbers(text), name, aliases)


def redact_contacts(text: str) -> str:
    """Remove email addresses, web addresses (with or without https://), and phone numbers."""
    text = normalize(text)
    text = _SCHEME.sub(" ", text)
    text = _EMAIL.sub("[email]", text)
    text = _SPACED_EMAIL.sub("[email]", text)
    text = _SPOKEN_EMAIL.sub("[email]", text)
    text = _URL.sub("[link]", text)
    text = _BARE_DOMAIN.sub(_link_or_keep, text)
    for pattern in (_PHONE, _INTERNATIONAL, _NATIONAL, _TRUNK, _SPACED_DIGITS):
        text = pattern.sub("[phone]", text)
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
    if len(part) > 4:
        return r"[\s.\-]?".join(letters)
    # A short name must be whole or spread out in full: "Ana" is not in "an A/B test".
    return rf"(?:{''.join(letters)}|{r'[\s.\-]'.join(letters)})"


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
    for part in sorted(long_parts, key=len, reverse=True):
        whole = rf"(?<!\w){_letters_pattern(part)}(?!\w)"
        if part >= _NO_ACCENTS:  # these scripts put no spaces between words
            whole = _letters_pattern(part)
        text = re.sub(whole, "[name]", text, flags=re.IGNORECASE)
    for nickname in known:
        if len(nickname) == 2:
            text = re.sub(rf"(?<!\w){re.escape(nickname)}(?!\w)", "[name]", text)
    return re.sub(r"\[name\](?:\s+\[name\])+", "[name]", text)  # "Nick Willen" -> one marker


@lru_cache(maxsize=4)
def _initial_pairs(text: str) -> frozenset[tuple[str, str]]:
    """Return the first letters of every two words in a row (kept, as it is asked per contact).

    "T.J." and "D'Angelo" count as one word, as in a contact's name, and also as two: "Acme.Jane".
    """
    found: set[tuple[str, str]] = set()
    for word in (r"\w+", rf"\w[\w.{_APOSTROPHES}]*"):
        found |= set(pairwise(_plain(w[0]) for w in re.findall(word, normalize(text))))
    return frozenset(found)


def remove_full_name(text: str, name: str, marker: str = "[name]") -> str:
    """Replace `name` where it stands in full ("Jane Sample"), leaving its single words alone.

    For text that isn't about the user (a pasted posting, a question), where removing every "Will"
    or "Grace" would damage more than it protects. A name of one word is left alone too.
    """
    parts = [p for p in re.split(r"[\s-]+", re.sub(r"\(.*?\)|,.*", " ", normalize(name))) if p]
    if len(parts) < 2:
        return text
    # Building the pattern is slow for thousands of contacts, so look at the initials first.
    if (_plain(parts[0][0]), _plain(parts[1][0])) not in _initial_pairs(text):
        return text
    whole = r"[\s-]+".join(_letters_pattern(part) for part in parts)
    return re.sub(rf"(?<!\w){whole}(?!\w)", marker, normalize(text), flags=re.IGNORECASE)


def personal_text(text: str, name: str, aliases: Sequence[str] = ()) -> str:
    """Prepare the user's own text for a Personal-tier prompt.

    Order: normalize and cut to a safe length, then birth dates and SSNs, addresses and contacts,
    then the name.
    """
    text = _redact_birth_and_ssn(normalize(text)[:MAX_INPUT_CHARS])
    return remove_name(redact_contacts(redact_address(text)), name, aliases)
