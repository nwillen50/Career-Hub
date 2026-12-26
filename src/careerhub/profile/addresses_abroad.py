"""Street addresses outside the United States, as resumes write them (CH-313).

Each pattern needs more than a number and a word, because a resume is full of both: a French street
word before the name ("12 Rue de Rivoli"), a German street ending with a postcode and city after it
("Hauptstraße 5, 10115 Berlin"), or a British postcode at the end of the line ("10 Downing Street,
London SW1A 2AA"). A street with none of these is left alone rather than guessed.
"""

from __future__ import annotations

import re

_FRENCH_TOWN = r"(?:,?[ \t]*(?:\n[ \t]*)?\d{5}[ \t]+[A-Z\u00c0-\u00de][\w'\u2019-]+)?"
_FRENCH = re.compile(
    r"\b(?!(?:19|20)\d\d\b)\d{1,4}(?:[ \t]?(?:bis|ter))?,?[ \t]+"
    r"(?i:rue|avenue|boulevard|bd|quai|chemin|impasse|all\u00e9e|cours)[ \t]+"
    r"(?:(?:de[ \t]+la|de[ \t]+l['\u2019]|du|des|de|la|le|les|d['\u2019]|l['\u2019])[ \t]*){0,2}"
    r"[A-Z\u00c0-\u00de][\w'\u2019-]+(?:[ \t]+[A-Z\u00c0-\u00de][\w'\u2019-]+){0,3}" + _FRENCH_TOWN
)
_GERMAN = re.compile(
    r"\b[A-Z\u00c4\u00d6\u00dc][\w.-]{0,40}?(?:[ \t-][A-Z\u00c4\u00d6\u00dc]\w{0,30})?"
    r"(?i:stra\u00dfe|strasse|str\.|platz|allee|gasse|damm|ufer|weg)[ \t]+\d{1,4}[ \t]?[a-z]?"
    r"[ \t]*[,\n|][ \t]*(?:[A-Z]{1,2}-)?\d{4,5}[ \t]+[A-Z\u00c4\u00d6\u00dc][\w-]+"
)
_BRITISH = re.compile(
    r"\b\d{1,4}[A-Za-z]?,?[ \t]+[A-Z][\w'\u2019-]*(?:[ \t]+[A-Z][\w'\u2019-]*){0,4}[ \t]*,"
    r"[ \t]*[A-Z][^\n\d]{1,40}?[ \t]+[A-Z]{1,2}\d[A-Z\d]?[ \t]?\d[A-Z]{2}\b"
)


def redact_address_abroad(text: str) -> str:
    """Remove French, German and British street addresses, with their postcode and city."""
    for pattern in (_FRENCH, _GERMAN, _BRITISH):
        text = pattern.sub("[address]", text)
    return text
