"""The form that edits `profile.md` from the Profile tab (CH-298, ADR-0053).

A field left as the page showed it is never touched, so the file keeps its comments and layout. A
mistake is explained beside its field, nothing is saved, and what was typed stays. When a change
would make the next nightly run score jobs again, which can cost money, the page says so and asks
for Save once more. Nothing here leaves this Mac.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from careerhub.core.localtime import local_time
from careerhub.core.models import utcnow
from careerhub.core.secrets import SecretsError
from careerhub.core.settings import load_settings
from careerhub.core.storage import StorageError
from careerhub.modules.jobs.interests import with_confirmed
from careerhub.modules.jobs.scoring import profile_snapshot
from careerhub.profile.changes import Fingerprint, check
from careerhub.profile.edit import FileChanged, edited_profile, read_text, save, version_of
from careerhub.profile.eligibility import parse_graduation
from careerhub.profile.facts import accepted_facts
from careerhub.profile.files import (
    ProfileFileError,
    load_preferences,
    parse_profile_doc,
    parse_yaml,
    profile_doc_path,
    split_profile,
)
from careerhub.profile.models import Preferences, ProfileDoc
from careerhub.profile.readiness import STARTER_NAME
from careerhub.profile.rubric import load_rubric

LISTS = ("aliases", "skills", "interests")
SCHOOL = ("school", "degree", "graduation")
MAX_LINE = 200
MAX_ITEMS = 300
MAX_ABOUT = 20_000
#: The most schools read from a form (a form shows the schools saved, and one or two empty rows).
MAX_SCHOOLS = 50
_GROUP = re.compile(r"\((?:[^()]|\([^()]*\))*\)")  # "(Spring, Hibernate)", also "(EC2 (spot), S3)"
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff]")
CHANGED = (
    "The file was changed after you opened this page, so nothing was saved. Copy anything you "
    "typed that you want to keep, then open the form again."
)


@dataclass(frozen=True)
class FormPage:
    """What the form shows: a value for every field, and anything to say about them."""

    values: dict[str, str]
    version: str
    schools: int = 0
    errors: dict[str, str] = field(default_factory=dict)
    problem: str | None = None
    #: True when `problem` can only be solved by opening the form again.
    reopen: bool = False
    #: Why the next nightly run would score jobs again; the user is asked to press Save once more.
    rescore: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class FileForm:
    """What the shared code needs to know about the form of one file."""

    path: Callable[[], Path]
    #: Compare what was typed with the file's text; return the changes to make, and the mistakes.
    read: Callable[[str | None, dict[str, str]], tuple[dict[str, Any], dict[str, str]]]
    #: Return the file's text with the changes made.
    edit: Callable[[str | None, Mapping[str, Any]], str]
    #: Say why a change from the first text to the second scores jobs again.
    reasons: Callable[[Session, str | None, str], list[str]]


def one_line(text: str) -> str:
    """Return `text` on one line, as a text box shows it, without control characters."""
    return " ".join(_CONTROL.sub(" ", text).split())


def many_lines(text: str) -> str:
    """Return `text` with plain line ends, without control characters or outer blank space."""
    return _CONTROL.sub(" ", text.replace("\r\n", "\n").replace("\r", "\n")).strip()


def shown_values(doc: ProfileDoc | None) -> dict[str, str]:
    """Return what the form shows for `doc`, by field name."""
    doc = doc or ProfileDoc(name="")
    values = {"name": one_line(doc.name), "about": many_lines(doc.about)}
    for name in LISTS:
        values[name] = "\n".join(one_line(item) for item in getattr(doc, name))
    for row, entry in enumerate(doc.education):
        values[f"school_{row}"] = one_line(entry.school)
        values[f"degree_{row}"] = one_line(entry.degree)
        values[f"graduation_{row}"] = entry.graduation.isoformat() if entry.graduation else ""
    return values


def _split_commas(line: str) -> list[str]:
    """Split at the commas that aren't inside brackets."""
    masked = _GROUP.sub(lambda group: "_" * len(group[0]), line)
    cuts = [-1, *(i for i, char in enumerate(masked) if char == ","), len(line)]
    return [line[a + 1 : b].strip() for a, b in zip(cuts, cuts[1:], strict=False)]


def split_items(text: str, known: list[str], commas: bool = True) -> list[str]:
    """Read a list typed one per line or (with `commas`) with commas, without repeats.

    A line that is already an item in the file (`known`) stays whole, commas and all.
    """
    kept = {one_line(item): item for item in known}
    found: dict[str, str] = {}
    for line in map(one_line, text.split("\n")):
        whole = line in kept or not commas or len(line) > MAX_ABOUT
        for item in [line] if whole else _split_commas(line):
            if item:
                found.setdefault(item.casefold(), kept.get(item, item))
    return list(found.values())


def read_date(text: str) -> date | None:
    """Read "2027-05-15", "15 May 2027", "May 2027" or "Spring 2027"; None if it isn't clear."""
    text = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", re.sub(r"(?i)\bsept\b\.?", "Sep", text))
    for form in ("%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y"):  # the day is kept
        with contextlib.suppress(ValueError):
            return datetime.strptime(text.replace(",", " ").replace("  ", " "), form).date()
    if re.search(r"\b\d{1,2}(?:st|nd|rd|th)?\b(?!-)", text.partition("-")[0]) and "-" not in text:
        return None  # a day that can't be: "31 June 2027"
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", text):
        return parse_graduation(text)
    try:
        return date.fromisoformat(text)
    except ValueError:  # 2027-06-31
        return None


def read_changes(
    original: str | None, typed: dict[str, str]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Compare what was `typed` with the file; return the changes to make, and the mistakes.

    A field that is missing from `typed` counts as not changed.
    """
    doc = parse_profile_doc(original) if original is not None else None
    shown = shown_values(doc)
    typed = {k: many_lines(v) if k in (*LISTS, "about") else one_line(v) for k, v in typed.items()}
    changed = {name for name, value in typed.items() if value != shown.get(name, "")}
    changes: dict[str, Any] = {}
    errors: dict[str, str] = {}

    name = typed.get("name", shown["name"])
    if not name or name.upper() == STARTER_NAME:
        errors["name"] = "Type your name, so it can be removed before a model reads your resume."
    elif "name" in changed:
        changes["name"] = name
    for key in LISTS:
        if key in changed:
            known = getattr(doc, key) if doc else []
            changes[key] = split_items(typed[key], known)
            if any(len(item) > MAX_LINE and item not in known for item in changes[key]):
                errors[key] = f"One of these is over {MAX_LINE} characters. Put each on its line."
            elif len(changes[key]) > max(MAX_ITEMS, len(known)):
                errors[key] = f"That is more than {MAX_ITEMS}. Keep the ones that matter most."
    if "about" in changed:
        changes["about"] = typed["about"]
        if len(typed["about"]) > MAX_ABOUT:
            errors["about"] = f"That is over {MAX_ABOUT:,} characters. Please shorten it."
    if any(key.startswith(SCHOOL) for key in changed):
        fields = parse_yaml(split_profile(original)[0], "profile.md") if original else {}
        changes["education"] = _schools(fields.get("education", []), shown, typed, changed, errors)
    for key in changed - errors.keys():
        if key not in (*LISTS, "about") and len(typed[key]) > MAX_LINE:
            errors[key] = f"That is over {MAX_LINE} characters. Please shorten it."
    order = ["name", "aliases", *(f"{p}_{row}" for row in range(MAX_SCHOOLS) for p in SCHOOL)]
    order += ["skills", "interests", "about"]  # as on the page, so the first mistake gets the focus
    return changes, dict(sorted(errors.items(), key=lambda item: order.index(item[0])))


def _schools(
    saved: list[dict[str, Any]],
    shown: dict[str, str],
    typed: dict[str, str],
    changed: set[str],
    errors: dict[str, str],
) -> list[dict[str, Any]]:
    """Return the education list after the edit. A row with every box emptied is taken out."""
    result = []
    for row in range(max(len(saved), MAX_SCHOOLS)):
        names = {part: f"{part}_{row}" for part in SCHOOL}
        entry = dict(saved[row]) if row < len(saved) else {}
        now = {part: typed.get(name, shown.get(name, "")) for part, name in names.items()}
        if not changed.intersection(names.values()):
            if entry:
                result.append(entry)
            continue
        if not any(now.values()):
            continue
        for part, ask in (("school", "Type the school's name."), ("degree", "Type the degree.")):
            if not now[part]:
                errors[names[part]] = ask
            elif names[part] in changed:
                entry[part] = now[part]
        if names["graduation"] in changed:
            when = read_date(now["graduation"])
            if when is not None:
                entry["graduation"] = when
            elif now["graduation"]:
                errors[names["graduation"]] = "Write the month and year, such as May 2027."
            else:
                entry["graduation"] = None  # not deleted: the comments around it stay
        result.append(entry)
    return result


def rescore_reasons(
    session: Session,
    before: tuple[ProfileDoc | None, Preferences | None],
    after: tuple[ProfileDoc, Preferences | None],
    unread: bool = False,
) -> list[str]:
    """Say why this edit makes the next nightly run score jobs again (empty if it doesn't).

    Also empty when that run scores them again anyway: nothing scored yet, or an earlier change.
    `unread` says that preferences.yaml has a mistake in it: that alone is not such a change.
    """
    settings = load_settings()
    try:
        rubric = load_rubric()
    except ProfileFileError:
        rubric = None

    def compare(doc: ProfileDoc, preferences: Preferences | None) -> Fingerprint:
        return check(
            profile_snapshot(
                with_confirmed(session, doc), accepted_facts(session), preferences, rubric
            ),
            settings.score_typo_distance,
            settings.score_free_text_change_percent,
            save=False,
        )

    earlier = compare(before[0], before[1]).reasons if before[0] is not None else []
    if earlier and not unread:
        return []
    return [reason for reason in compare(*after).reasons if reason not in earlier]


def open_form() -> FormPage:
    """Read `profile.md` for the form. Raises `ProfileFileError` if it can't be read."""
    text = read_text(profile_doc_path())
    doc = parse_profile_doc(text) if text is not None else None
    rows = len(doc.education) if doc else 0
    return FormPage(shown_values(doc), version_of(text), rows + 1)


def submit(
    form: FileForm,
    typed: dict[str, str],
    version: str,
    confirmed: bool,
    open_session: Callable[[], AbstractContextManager[Session]],
) -> FormPage | None:
    """Save what was typed. Returns the page to show instead when it wasn't saved."""
    path = form.path()
    rows = 1 + max((int(k.rpartition("_")[2]) for k in typed if k.startswith("school_")), default=0)

    def again(**problem: Any) -> FormPage:
        return FormPage(typed, version, rows, **problem)

    try:
        original = read_text(path)
        changes, errors = form.read(original, typed)
        if version_of(original) != version:
            # The second of two clicks: the first one saved exactly this.
            if not errors and form.edit(original, changes) == original:
                return None
            return again(problem=CHANGED, reopen=True)
        if errors:
            return again(errors=errors)
        after = form.edit(original, changes)
        if not confirmed and after != original:
            try:
                with open_session() as session:
                    reasons = form.reasons(session, original, after)
            except (StorageError, SecretsError):
                reasons = []  # the next run can't open the data either
            if reasons:
                return again(rescore=reasons)
        save(path, version, lambda text: form.edit(text, changes), local_time(utcnow()))
    except FileChanged:
        return again(problem=CHANGED, reopen=True)
    except ProfileFileError as error:
        return again(problem=f"Nothing was saved. {error}", reopen=True)
    except OSError:
        return again(problem=f"{path.name} could not be written, so nothing was changed.")
    return None


def _about_you_reasons(session: Session, before: str | None, after: str) -> list[str]:
    preferences, unread = None, False
    try:
        preferences = load_preferences()
    except ProfileFileError:
        unread = True
    old = parse_profile_doc(before) if before is not None else None
    new = parse_profile_doc(after)
    return rescore_reasons(session, (old, preferences), (new, preferences), unread)


ABOUT_YOU = FileForm(profile_doc_path, read_changes, edited_profile, _about_you_reasons)


def read_typed(body: bytes) -> dict[str, str]:
    """Return the fields of a posted form that belong to this form."""
    form = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
    names = {"name", "about", *LISTS}
    names |= {f"{part}_{row}" for part in SCHOOL for row in range(MAX_SCHOOLS)}
    return {name: form[name][0] for name in names if name in form}


def add_form_routes(
    app: FastAPI,
    open_session: Callable[[], AbstractContextManager[Session]] | None,
    address: str,
    form: FileForm,
    opened: Callable[[], FormPage],
    typed: Callable[[bytes], dict[str, str]],
    render: Callable[[Request, FormPage], Response],
) -> None:
    """Add the page `/profile/<address>`: the form, and saving it."""

    @app.get(f"/profile/{address}", response_class=HTMLResponse)
    def show(request: Request) -> Response:
        return render(request, opened())

    @app.post(f"/profile/{address}")
    async def save_form(request: Request) -> Response:
        if open_session is None:
            return HTMLResponse("Not found.", status_code=404)
        body = await request.body()
        posted = parse_qs(body.decode("utf-8", "replace"))
        version, confirmed = posted.get("version", [""])[0], "confirmed" in posted
        page = await run_in_threadpool(submit, form, typed(body), version, confirmed, open_session)
        if page is not None:
            return render(request, page)
        return RedirectResponse(f"/profile?saved={address}#{address}-h", status_code=303)
