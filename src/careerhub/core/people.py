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

_LINKEDIN = re.compile(
    r"(?:[a-z]{1,3}\.)?linkedin\.com(?=/)"
)  # also uk.linkedin.com, m.linkedin.com


def name_key(name: str) -> str:
    """Fold case (all alphabets, not just ASCII) and collapse spaces, so names compare fairly."""
    return " ".join(unicodedata.normalize("NFC", name).split()).casefold()


def profile_key(url: str | None) -> str:
    """Return the part of a profile link that says whose it is, or "" without a link.

    "https://www.LinkedIn.com/in/ada/?trk=x" and "linkedin.com/in/ada" give the same key.
    """
    text = unicodedata.normalize("NFC", unquote((url or "").strip())).lower()
    text = re.sub(r"^https?://", "", text).removeprefix("www.")
    text = re.split(r"[?#]", text, maxsplit=1)[0].rstrip("/")
    return _LINKEDIN.sub("linkedin.com", text)


def different_profiles(a: str | None, b: str | None) -> bool:
    """Say whether two links are the LinkedIn profiles of two different people."""
    keys = {profile_key(a), profile_key(b)}
    return len(keys) == 2 and all(key.startswith("linkedin.com/in/") for key in keys)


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
        found = [(self._names, name_key(person.full_name))]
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
        """Return the people with this name, ignoring case and spacing."""
        return list(self._names.get(name_key(name), []))
