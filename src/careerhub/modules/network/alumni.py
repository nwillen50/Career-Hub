"""Imports an alumni list the user provides (a club or career-office export) into `Person` rows.

This is the only way alumni enter Career Hub: no school directory is scraped (PRD). The file can be
CSV (any delimiter), TSV, or Excel, with title rows above the header and whatever column names the
source used (`layouts.py` matches them by synonym). Only a name (or first and last name) and a
company are required. The group (school or club) comes from a Group column or from `group=` for the
whole file, which is the usual case.

A person already known (same profile URL, or email, or the same name at the same company) is not
duplicated: the alumni tag is *added* to what the user already has in `how_known`, which is never
overwritten. Class year, major, and location, if present, go in a new person's notes. Re-importing
the same file changes nothing. `preview_alumni` reports how a file would be read and what would
happen, without saving anything and without showing anyone's details.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.orm import Session

from careerhub.core.companies import get_or_create_company, names_of
from careerhub.core.models import Company, Person
from careerhub.core.names import company_key
from careerhub.core.people import (
    PeopleIndex,
    different_profiles,
    employer_before,
    first_name_first,
    name_key,
    names_before,
    note_move,
    profile_key,
    same_profile,
)
from careerhub.core.search import fold
from careerhub.modules.network.layouts import EXTRA_FIELDS, Table, other_sheets, read_table
from careerhub.modules.network.schools import school_key, two_digit_years
from careerhub.profile.files import ProfileFileError

ORIGIN = "alumni_list"


@dataclass(frozen=True)
class AlumniReport:
    """What an alumni import did."""

    created: int = 0
    tagged: int = 0  # already known; the alumni tag was added
    unchanged: int = 0
    skipped: int = 0  # rows missing a name or company
    skipped_for: tuple[str, ...] = ()  # which of "name", "company", "group" the skipped rows lacked
    moved: int = 0  # already known; the list has them at another employer now
    truncated: bool = False  # the file had more rows than are read; the rest were ignored


@dataclass(frozen=True)
class Preview:
    """How a file would be read: column names and counts only, never people's details."""

    header_row: int
    mapping: dict[str, str] = field(default_factory=dict)  # field -> the header it came from
    ignored: tuple[str, ...] = ()
    report: AlumniReport = field(default_factory=AlumniReport)


def tag_for(group: str) -> str:
    """Return the `how_known` text for membership in `group`."""
    # ";" separates notes in `how_known`, so one inside a group name would split the tag apart
    return f"alumni: {group.strip().replace(';', ',')}"


def _check(table: Table, path: Path, group: str | None) -> None:
    """Raise `ProfileFileError` if the file lacks a name, a company, or a group."""
    problems = []
    if not table.has_name:
        problems.append("Name (or First Name and Last Name)")
    if "company" not in table.mapping:
        problems.append("Company")
    wrong_sheet = other_sheets(path) if problems else ""
    if "group" not in table.mapping and not (group and group.strip()):
        problems.append('a Group column (or add --group "Your school")')
    if problems:
        raise ProfileFileError(f"{path.name} needs {', '.join(problems)}.{wrong_sheet}")


def import_alumni(
    session: Session,
    path: Path,
    group: str | None = None,
    sheet: str | None = None,
    overrides: dict[str, str] | None = None,
    commit: bool = True,
    aliases: Mapping[str, str] | None = None,
) -> AlumniReport:
    """Read the list at `path` and add or tag people. Raises `ProfileFileError` if unusable."""
    table = read_table(path, sheet, overrides)
    _check(table, path, group)
    created = tagged = unchanged = skipped = 0
    lacked: set[str] = set()
    people = PeopleIndex(session)
    moved = 0
    taken: set[int] = set()  # people an earlier row of this file already stands for
    by_email: dict[str, list[Person]] = {}  # and the email it gave: it may not be the one saved
    for row in table.rows:
        # "N/A" is no employer, club or school; every person with it would share one.
        given = {f: "" if _placeholder(v := table.get(row, f)) else v for f in table.mapping}
        name = table.person_name(row)
        name = "" if _placeholder(name) else name
        company_name = given.get("company", "")
        row_group = (given.get("group") or (group or "")).strip()
        if group and group.strip() and table.has_degree_program:
            row_group = group.strip()  # not "Computer Science" (CH-355)
        if not (name and company_name and row_group):
            skipped += 1
            lacked.update(
                n
                for n, v in (("name", name), ("company", company_name), ("group", row_group))
                if not v
            )
            continue
        company = _company(session, company_name, aliases)
        email, url = _valid_email(table.get(row, "email")), _valid_url(table.get(row, "url"))
        tag = tag_for(row_group)
        year = given.get("class_year", "")

        def someone_else(p: Person, year: str = year, tag: str = tag, email: str = email) -> bool:
            in_this_list = tag in _notes(p.how_known)
            return (in_this_list and _another_year(p, year, tag)) or bool(
                p.id in taken and email and p.email
            )

        listed = by_email.setdefault(email.casefold(), []) if email else []
        known = [
            *people.with_link(url),
            *(p for p in listed if not different_profiles(url, p.profile_url)),
        ]
        person = next(
            (
                p
                for p in known
                if any(_same_person(n, name) for n in (p.full_name, *names_before(p.notes)))
                or _one_profile(p, name, url)
            ),
            None,
        )
        person = person or _find(people, name, company, email, url, someone_else)
        school = given.get("school", "")
        title = given.get("title") or None
        # Only an update of the list that first gave them moves someone: another group's may be
        # older, and a second row in this one may be an earlier job.
        if person is not None:
            _correct_saved_group(person, tag)
        updated = person is not None and _first_list(person) == tag and person.id not in taken
        if person is not None and updated and _has_moved(person, company, email, url):
            note_move(person)
            person.company, person.title = company, title
            moved += 1
        if person is None:
            extras = "; ".join(
                f"{label}: {value}"
                for label, value in ((f.replace("_", " "), given.get(f)) for f in EXTRA_FIELDS)
                if value
            )
            person = Person(
                full_name=name,
                company=company,
                title=title,
                email=email or None,
                profile_url=url or None,
                origin=ORIGIN,
                how_known=tag,
                notes=extras or None,
                schools=[school] if school else None,
            )
            session.add(person)
            created += 1
        elif tag in _notes(person.how_known):
            unchanged += 1
            _add_school(person, school)
        else:
            person.how_known = f"{person.how_known}; {tag}" if person.how_known else tag
            _add_school(person, school)
            tagged += 1
        _keep_year(person, year, tag)
        session.flush()  # gives a new person's company its id
        taken.add(person.id)
        listed.append(person)
        people.add(person)  # so a repeat of the same person later in the file is found
    if commit:
        session.commit()
    return AlumniReport(
        created, tagged, unchanged, skipped, tuple(sorted(lacked)), moved, table.truncated
    )


def preview_alumni(
    session: Session,
    path: Path,
    group: str | None = None,
    sheet: str | None = None,
    overrides: dict[str, str] | None = None,
    aliases: Mapping[str, str] | None = None,
) -> Preview:
    """Say how `path` would be read and what an import would do, saving nothing."""
    table = read_table(path, sheet, overrides)
    _check(table, path, group)
    try:
        report = import_alumni(
            session, path, group, sheet, overrides, commit=False, aliases=aliases
        )
    finally:
        session.rollback()
    mapping = {name: table.header[index] for name, index in table.mapping.items()}
    return Preview(table.header_row, mapping, tuple(table.ignored), report)


def _add_school(person: Person, school: str) -> None:
    """Remember `school` for `person` (a school already there, by key, is not added again)."""
    if school and school_key(school) not in {school_key(s) for s in person.schools or []}:
        person.schools = [*(person.schools or []), school]


def _company(session: Session, name: str, aliases: Mapping[str, str] | None = None) -> Company:
    company = get_or_create_company(session, name, aliases)
    if company is None:
        company = get_or_create_company(session, "unknown company")
    assert company is not None
    return company


_EMAIL_SHAPE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s.]+")
_URL_SHAPE = re.compile(r"(?i)(?:https?://)?[\w-]+(?:\.[\w-]+)+(?:[/?#]\S*)?")


_PLACEHOLDERS = frozenset(
    ("n/a", "na", "none", "null", "unknown", "tbd", "-", "--", ".", "?")
    + ("#n/a", "#ref!", "#value!", "#name?", "#div/0!", "#null!", "#num!")  # Excel's own errors
)


def _placeholder(value: str) -> bool:
    """Say whether a cell holds a stand-in for "nothing" ("N/A", "-", "unknown")."""
    return value.strip().lower() in _PLACEHOLDERS


def _valid_email(value: str) -> str:
    """Return `value` if it looks like an email address, else '' (so 'N/A' or '-' is ignored)."""
    value = value.strip()
    return value if _EMAIL_SHAPE.fullmatch(value) else ""


def _valid_url(value: str) -> str:
    """Return `value` if it looks like a web address, else ''."""
    value = value.strip()
    return value if _URL_SHAPE.fullmatch(value) else ""


def _same_person(a: str, b: str) -> bool:
    """Say whether two names can be one person: they share every word of the shorter name.

    "Ada Sample" and "Augusta Ada Sample" can; "John Smith" and "Jane Smith" cannot (relatives can
    share an email address). Commas and hyphens count as spaces.
    """
    words_a, words_b = (set(re.split(r"[\s,\-]+", name_key(n))) - {""} for n in (a, b))
    shorter, longer = sorted((words_a, words_b), key=len)
    return bool(shorter) and shorter <= longer


def _one_profile(person: Person, name: str, url: str) -> bool:
    """Say whether a row is `person` by their own LinkedIn profile, though the first names differ.

    "Mike Chen" there is "Michael Chen" in a school's list. The last name must be the same: a link
    can be copied into the wrong row (CH-369).
    """
    if not same_profile(url, person.profile_url):
        return False
    first, second = (
        fold(name_key(first_name_first(text))).split(",")[0].split()
        for text in (person.full_name, name)
    )
    return bool(first and second) and first[-1] == second[-1]


def _has_moved(person: Person, company: Company, email: str, url: str) -> bool:
    """Say whether an updated list has someone it gave us at a new employer (CH-321).

    A name alone is not enough, and neither is a list that is older than their last move. What
    LinkedIn says about its own people is newer than most lists, so it stays.
    """
    same = (email and email.casefold() == (person.email or "").casefold()) or (
        url and profile_key(url) == profile_key(person.profile_url)
    )
    return bool(
        same
        and person.origin == ORIGIN
        and person.company_id != company.id
        and company.name_key != company_key("unknown company")
        and not names_of(company) & employer_before(person)
    )


def _first_list(person: Person) -> str | None:
    """Return the tag of the first alumni list `person` was in."""
    return next((n for n in _notes(person.how_known) if n.startswith("alumni: ")), None)


def _correct_saved_group(person: Person, tag: str) -> None:
    """Put `tag` where an import before CH-382 saved "alumni: N/A", which kept them from moving."""
    notes = _notes(person.how_known)
    if any(n.startswith("alumni: ") and _placeholder(n.removeprefix("alumni: ")) for n in notes):
        named = [
            tag if n.startswith("alumni: ") and _placeholder(n.removeprefix("alumni: ")) else n
            for n in notes
        ]
        person.how_known = "; ".join(dict.fromkeys(named))


def _saved_year(person: Person, tag: str) -> str:
    """Return the class year this group's list gave for `person`, or "".

    A new person's notes start with "class year: 1998", from the first list they were in. Later
    lists add a line of their own (see `_keep_year`): a BA and an MBA have two years.
    """
    notes = person.notes or ""
    group = re.escape(tag.removeprefix("alumni: "))
    own = re.search(rf"^class year \({group}\): (.+)$", notes, re.MULTILINE)
    first = re.match(r"class year: ([^;\n]+)", notes) if _first_list(person) == tag else None
    found = own or first
    return found[1].strip() if found else ""


def _keep_year(person: Person, year: str, tag: str) -> None:
    """Note the class year a list gives for someone already known, so a namesake is told apart."""
    if re.search(r"\d\d", year) and not _saved_year(person, tag):
        line = f"class year ({tag.removeprefix('alumni: ')}): {year}"
        person.notes = f"{person.notes}\n{line}" if person.notes else line


def _another_year(person: Person, year: str, tag: str) -> bool:
    """Say whether this group's list gave `person` another class year ("1998", "BA 1998", "'98")."""
    ours, theirs = two_digit_years(_saved_year(person, tag)), two_digit_years(year)
    return bool(ours and theirs and not ours & theirs)


def _find(
    people: PeopleIndex,
    name: str,
    company: Company,
    email: str,
    url: str,
    someone_else: Callable[[Person], bool] = lambda person: False,
) -> Person | None:
    """Find an existing person: a matching link or email, or the same name at the same company.

    A shared email or link also needs the names to be compatible ("Ada Sample" and "Augusta Ada
    Sample"), because an office address, a copied cell, or a relative's shared address must not
    merge different people. A namesake with another LinkedIn profile is another person, and so is
    anyone `someone_else` says is: one with another class year in the same list, or with another
    email when an earlier row of the file already stands for the one saved (CH-321).
    """
    for found in [*people.with_link(url), *people.with_email(email)]:
        if _same_person(found.full_name, name) or _one_profile(found, name, url):
            return found
    namesakes = [
        p
        for p in people.named(name)
        if not different_profiles(url, p.profile_url) and not someone_else(p)
    ]
    for found in namesakes:
        if found.company_id == company.id:
            return found
    for found in namesakes:  # the list is older than their last move
        if names_of(company) & employer_before(found):
            return found
    return None


def _notes(how_known: str | None) -> list[str]:
    """Split `how_known` into its `;`-separated notes (so tags match whole, not by substring)."""
    return [note.strip() for note in (how_known or "").split(";") if note.strip()]
