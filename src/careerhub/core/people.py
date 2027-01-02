"""Finding a person who is already saved, however their name or profile link is written (CH-271).

LinkedIn's export and alumni lists describe the same people differently: "Ada Sample" and
"ada sample", "linkedin.com/in/ada/" and "https://www.linkedin.com/in/ada". Both importers look
people up here, so one person isn't saved twice. Two different people can also share a name and an
employer; when both have a LinkedIn profile and the profiles differ, they are never matched.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from urllib.parse import unquote

from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.models import Person
from careerhub.core.names import company_key
from careerhub.core.search import fold

_LINKEDIN = re.compile(
    r"(?:[a-z]{1,3}\.)?linkedin\.com(?=/)"
)  # also uk.linkedin.com, m.linkedin.com

_FORMERLY = "Formerly at "
_NAMED = "Formerly named "


def name_key(name: str) -> str:
    """Fold case (all alphabets, not just ASCII) and collapse spaces, so names compare fairly."""
    return " ".join(unicodedata.normalize("NFC", name).split()).casefold()


#: What may follow a whole name after a comma. As written: "Lee, MA" has a degree, "Lee, Ma" a name.
_CREDENTIALS = frozenset(
    "MBA PhD PHD MD JD MPH RN CPA CFA PMP PE Esq MA MS MSc BA BS BSc LLM Jr Sr II III IV".split()
)
#: Small words that begin a last name: "de la Cruz, Ana".
_BEFORE_A_LAST_NAME = frozenset("de la del der den van von da du dos das bin al el le".split())


def first_name_first(name: str) -> str:
    """Turn "Lee, Di" around (CH-337). "Di Lee, MBA" stays: before its comma is a whole name.

    So does "Garcia Lopez, Maria", because "Di Lee, Recruiter" looks the same.
    """
    last, *rest = (part.strip() for part in name.split(","))
    *small, _ = last.split() or [""]
    if not last or not rest or not rest[0] or rest[0].replace(".", "") in _CREDENTIALS:
        return name
    if any(word.lower() not in _BEFORE_A_LAST_NAME for word in small):
        return name
    return ", ".join((f"{rest[0]} {last}", *rest[1:]))


def profile_key(url: str | None) -> str:
    """Return the part of a profile link that says whose it is, or "" without a link.

    "https://www.LinkedIn.com/in/ada/?trk=x", "linkedin.com/in/ada/en" and "linkedin.com/in/ada"
    give the same key. Other sites may name the person after "?" ("/profile?id=1"), so it stays.
    """
    text = unicodedata.normalize("NFC", unquote((url or "").strip())).lower()
    text = re.sub(r"^https?://", "", text).removeprefix("www.")
    text = _LINKEDIN.sub("linkedin.com", text)
    if match := re.match(r"linkedin\.com/in/[^/?#]+", text):
        return match[0]
    return text.rstrip("/")


def same_profile(a: str | None, b: str | None) -> bool:
    """Say whether two links are one person's LinkedIn profile."""
    key = profile_key(a)
    return key.startswith("linkedin.com/in/") and key == profile_key(b)


def different_profiles(a: str | None, b: str | None) -> bool:
    """Say whether two links are the LinkedIn profiles of two different people.

    LinkedIn also has a coded link for everyone ("/in/ACoAAB..."), which says nothing next to a
    chosen one.
    """
    keys = {profile_key(a), profile_key(b)}
    start = "linkedin.com/in/"
    return len(keys) == 2 and all(
        key.startswith(start) and not key.startswith(start + "acoa") for key in keys
    )


def employer_before(person: Person) -> set[str]:
    """Return the company keys of the employers `person` was saved at before (see `note_move`)."""
    lines = (person.notes or "").splitlines()
    return {company_key(n.removeprefix(_FORMERLY)) for n in lines if n.startswith(_FORMERLY)}


def names_before(notes: str | None) -> list[str]:
    """Return the names a person was saved under before, from their notes (see `rename`)."""
    return [n.removeprefix(_NAMED) for n in (notes or "").splitlines() if n.startswith(_NAMED)]


def rename(person: Person, name: str) -> None:
    """Give `person` a new name and remember the old one.

    An older list still finds them by it, and it is still removed before a model reads your resume,
    which may name them the old way (CH-355).
    """
    if person.full_name not in names_before(person.notes):
        line = f"{_NAMED}{person.full_name}"
        person.notes = f"{person.notes}\n{line}" if person.notes else line
    person.full_name = name


def note_move(person: Person) -> None:
    """Remember the employer `person` is leaving, so an older list still finds them there."""
    if person.company is not None and person.company.name_key not in employer_before(person):
        line = f"{_FORMERLY}{person.company.name}"
        person.notes = f"{person.notes}\n{line}" if person.notes else line


class PeopleIndex:
    """Everyone saved, by profile link and by name. Read once, then kept up to date by `add`."""

    def __init__(self, session: Session) -> None:
        """Read everyone saved so far, oldest first."""
        self._exact: dict[str, Person] = {}
        self._links: dict[str, list[Person]] = defaultdict(list)
        self._names: dict[str, list[Person]] = defaultdict(list)
        self._emails: dict[str, list[Person]] = defaultdict(list)
        for person in session.scalars(select(Person).order_by(Person.id)):
            self.add(person)

    def add(self, person: Person) -> None:
        """Remember `person` (again after a change: every spelling seen keeps finding them)."""
        names = [person.full_name, first_name_first(person.full_name), *names_before(person.notes)]
        found = [(self._names, fold(name_key(name))) for name in names]
        if person.profile_url:
            self._exact.setdefault(person.profile_url, person)
            found.append((self._links, profile_key(person.profile_url)))
        if person.email:
            found.append((self._emails, person.email.strip().lower()))
        for index, key in found:
            if key and person not in index[key]:
                index[key].append(person)

    def with_link(self, url: str) -> list[Person]:
        """Return the people with this profile link, the one written exactly the same first."""
        exact = self._exact.get(url)
        people = list(self._links.get(profile_key(url), [])) if profile_key(url) else []
        return [exact, *(p for p in people if p is not exact)] if exact else people

    def with_email(self, email: str) -> list[Person]:
        """Return the people with this email address, ignoring case."""
        return list(self._emails.get(email.strip().lower(), [])) if email.strip() else []

    def named(self, name: str) -> list[Person]:
        """Return the people with this name, ignoring case, spacing and accents.

        A school's list often has "Jose Garcia" for LinkedIn's "José García" (CH-369).
        """
        return list(self._names.get(fold(name_key(name)), []))
