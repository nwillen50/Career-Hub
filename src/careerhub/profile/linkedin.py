"""Imports the connections from a LinkedIn data export into `Person` and `Company` rows.

LinkedIn's export has no API behind it: the user downloads it and unzips it into
`inputs/linkedin/` in the data folder. `Connections.csv` starts with a few lines of notes, then a
header row (`First Name,Last Name,URL,Email Address,Company,Position,Connected On`).

Run it with `hub people import-linkedin` (CH-231). Re-importing is safe: a person is matched by
profile URL (or, without one, by name and company), and only fields that come from LinkedIn (title,
company, email) are refreshed. LinkedIn leaves most emails blank, so a blank one never replaces an
email the user typed. Notes and "how I know them" written by the user are never touched, and nobody
is ever deleted.
"""

from __future__ import annotations

import csv
import io
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from careerhub.core.companies import get_or_create_company
from careerhub.core.models import Company, Person
from careerhub.core.names import company_key
from careerhub.core.paths import data_dir
from careerhub.core.people import (
    PeopleIndex,
    different_profiles,
    name_key,
    note_move,
    profile_key,
    rename,
)
from careerhub.core.textfile import decode_text, unclosed_quote
from careerhub.profile.files import ProfileFileError

CONNECTIONS_FILENAME = "Connections.csv"
ORIGIN = "linkedin_export"
#: The header row, quoted or not, and what separates its columns (Excel may save ";" or tabs).
_HEADER = re.compile(r'^(?P<row>"?First Name"?(?P<delimiter>[,;\t]))', re.I | re.M)


@dataclass(frozen=True)
class ImportReport:
    """What an import did. `found` is False when there was no file to read."""

    found: bool
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: int = 0  # rows with no name


def connections_path() -> Path:
    """Return where `Connections.csv` should be (it may not exist)."""
    return data_dir() / "inputs" / "linkedin" / CONNECTIONS_FILENAME


def import_connections(
    session: Session, path: Path | None = None, aliases: Mapping[str, str] | None = None
) -> ImportReport:
    """Read `Connections.csv` and add or refresh people. A missing file is reported, not raised.

    `aliases` are the user's company aliases, so people at an old company name join the new one.

    Raises:
        ProfileFileError: the file exists but can't be read, or has no recognizable header row.

    """
    path = path or connections_path()
    if not path.exists():
        return ImportReport(found=False)
    created = updated = unchanged = skipped = 0
    rows, people = _read_rows(path), PeopleIndex(session)
    links = Counter(profile_key(row.get("URL", "")) for row in rows)
    namesakes = Counter(name_key(_name_in(row)) for row in rows)
    for row in rows:
        name = _name_in(row)
        if not name:
            skipped += 1
            continue
        employer, url = row.get("Company", ""), row.get("URL", "").strip()
        # An alias added since the last import must still find people saved under the old name.
        keys = {company_key(employer), company_key(employer, aliases)} - {""}
        company = get_or_create_company(session, employer, aliases)
        # Only one connection in this file has the name: a saved one whose link is gone changed it.
        gone = None if namesakes[name_key(name)] > 1 else links
        person = _find_person(people, name, url, company, keys, gone)
        # Married, or written another way since: the link says it is the same person (CH-355).
        renamed = False
        if person is not None and person.origin == ORIGIN and person.full_name != name:
            link = profile_key(url)
            whose = re.fullmatch(r"linkedin\.com/in/.+", link) and links[link] == 1
            if whose and link == profile_key(person.profile_url):
                rename(person, name)
                renamed = True
        wanted: dict[str, Any] = {
            "title": row.get("Position", "").strip() or None,
            "email": row.get("Email Address", "").strip() or None,
            "company": company,
            "profile_url": url or None,
            "linkedin_connected": True,
        }
        if person is not None:
            # LinkedIn's blanks never erase an email or address, or anything on a person who came
            # from another list. On its own people a blank company means they left the job.
            ours = ("email", "profile_url") if person.origin == ORIGIN else tuple(wanted)
            wanted.update({f: getattr(person, f) for f in ours if wanted[f] is None})
            # Nothing says whether you typed the saved email or an import did, so it stays: people
            # leave an old work address on LinkedIn for years (CH-321).
            wanted["email"] = person.email or wanted["email"]
        if person is None:
            person = Person(full_name=name, origin=ORIGIN, **wanted)
            session.add(person)
            created += 1
        elif renamed or any(getattr(person, f) != value for f, value in wanted.items()):
            if person.company is not company:
                note_move(person)
            for field, value in wanted.items():
                setattr(person, field, value)
            updated += 1
        else:
            unchanged += 1
        people.add(person)
    session.commit()
    return ImportReport(True, created, updated, unchanged, skipped)


def _name_in(row: Mapping[str, str]) -> str:
    return f"{row.get('First Name', '')} {row.get('Last Name', '')}".strip()


def _read_rows(path: Path) -> list[dict[str, str]]:
    """Return the data rows, skipping the notes that come before the header."""
    try:
        text = decode_text(path.read_bytes())
    except OSError as error:
        raise ProfileFileError(f"{path.name} can't be opened ({type(error).__name__}).") from None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    header = _HEADER.search(text)
    if header is None:
        raise ProfileFileError(f"{path.name} has no header row starting with 'First Name'.")
    if (line := unclosed_quote(text[header.start("row") :], header["delimiter"])) is not None:
        line += text.count("\n", 0, header.start("row"))
        raise ProfileFileError(
            f'{path.name} opens a quote (") in the row at line {line} and never closes it, so the '
            "rows after it can't be read. Correct that row and import the file again."
        )
    try:
        # A StringIO rather than a list of lines: only the CSV reader knows which line breaks end
        # a row and which are inside a quoted job title.
        table = csv.DictReader(
            io.StringIO(text[header.start("row") :], newline=""),
            delimiter=header["delimiter"],
            skipinitialspace=True,  # as in `unclosed_quote`, or the two would disagree
        )
        return [{key: (value or "") for key, value in row.items() if key} for row in table]
    except csv.Error:
        raise ProfileFileError(f"{path.name} can't be read as a table (CSV).") from None


def _find_person(
    people: PeopleIndex,
    name: str,
    url: str,
    company: Company | None,
    keys: set[str],
    links: Counter[str] | None,
) -> Person | None:
    """Find an existing person by profile URL, else by name and company.

    `company` is where the row's employer belongs now, after merges and aliases; `keys` are its
    names, which find someone saved under the old one.

    The person may come from another list, such as alumni. With no company to go by, a name alone
    is only enough for someone LinkedIn already gave us.

    `links` are the links in this file, or None if it has several people with the name. It has every
    connection once, so a saved link that is gone from it is an old one of somebody who changed it,
    not another person's (CH-355). They must have an employer in common.
    """
    if url:
        found = people.with_link(url)
        if found:
            return found[0]
    for person in people.named(name):
        # A different profile means a different person who happens to share a name. Every link in
        # LinkedIn's own file is a profile; an alumni list may give a personal website instead.
        from_linkedin = person.origin == ORIGIN
        if url and person.profile_url:
            gone = links is not None and profile_key(person.profile_url) not in links
            changed = from_linkedin and gone and company is not None
            if not changed and (from_linkedin or different_profiles(url, person.profile_url)):
                continue
        if company is None:
            if person.company is None and from_linkedin:
                return person
        elif person.company is not None and (
            person.company.id == company.id or person.company.name_key in keys
        ):
            return person
    return None
