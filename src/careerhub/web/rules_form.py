"""The form that edits the rules in `preferences.yaml` from the Profile tab (CH-298, ADR-0053).

It works like the About you form (`profile_form.py`), whose code it shares: only what was edited is
written, a mistake is explained beside its field, and what was typed stays. Settings that the form
doesn't show (aliases, dates, the weekly plan's details) stay as they are in the file.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs

from sqlalchemy.orm import Session

from careerhub.modules.jobs.places import city_country, parse_place, place_key, state_code
from careerhub.profile.edit import edited_preferences, read_text, version_of
from careerhub.profile.files import (
    ProfileFileError,
    load_profile_doc,
    parse_yaml,
    preferences_path,
    validate_model,
)
from careerhub.profile.models import Preferences
from careerhub.web.profile_form import (
    MAX_ITEMS,
    MAX_LINE,
    FileForm,
    FormPage,
    many_lines,
    one_line,
    rescore_reasons,
    split_items,
)

LISTS = ("locations", "excluded_companies", "excluded_title_words")
MODES = ("remote_ok", "hybrid_ok", "onsite_ok")
AUTHORIZATIONS = (
    ("", "Not set"),
    ("us_citizen", "I am a US citizen"),
    ("work_authorized", "I can work there without a sponsor"),
    ("needs_sponsorship", "I need a sponsor"),
)
#: The order of the fields on the page.
ORDER = (
    *("locations", *MODES, "min_salary_usd", "excluded_companies", "excluded_title_words"),
    *("work_authorization", "weekly_time_budget_hours"),
)
_IN_FILE = {
    name: f"hard_constraints.{name}" for name in (*LISTS, *MODES, "min_salary_usd")
}  # the others are at the top of the file
_PAY = re.compile(r"\$?\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.0+)?\s*(k)?", re.I)


#: What may follow the comma in one company's name: "Acme, Inc.", "Acme, B.V."
_LEGAL = re.compile(
    r"(?:inc|incorporated|llc|ltd|limited|corp|corporation|co|company|lp|llp|pllc|plc|pc|pbc|gmbh"
    r"|ag|sa|se|nv|bv|ab|as|srl|spa|na|the|(?:pte|pvt|pty)\s*(?:ltd|limited)?)",
    re.IGNORECASE,
)
#: Names with commas of their own: "Skadden, Arps, ... and Flom", "University of X, Berkeley".
_ONE_NAME = re.compile(r"&|\band\b|\buniversity\b", re.IGNORECASE)
#: Said beside a place, and no place itself.
_BESIDE = re.compile(r"(?:remote|hybrid|on-?\s?site|\d{5}(?:-\d{4})?|.*\bbay area)", re.IGNORECASE)
#: Names of the form's boxes that say what was asked about before (see `read_changes`).
ASKED = {name: f"asked_{name}" for name in ("locations", "excluded_companies")}


def _looks_like_several(name: str, item: str) -> bool:
    """Say whether one line of a one-per-line box holds several places or companies (CH-314).

    Saved as one place, "Boston, New York, Austin" would hide the jobs in Boston. "Boston, MA, USA",
    "Rochester, New York" and "Acme, Inc." are one item each.
    """
    first, *rest = [part.strip() for part in item.split(",") if part.strip()] or [""]
    if name == "excluded_companies":
        plain = (re.sub(r"[./]", "", part) for part in rest)
        return not _ONE_NAME.search(item) and any(not _LEGAL.fullmatch(part) for part in plain)
    if name != "locations":
        return False
    metro = {"new york", "new york city", "nyc", "brooklyn", "manhattan", "queens", "bronx"}
    one = place_key(first)
    for part in rest:
        two = place_key(part)
        same = one == two or {one, two} <= metro
        if city_country(part) is None or _BESIDE.fullmatch(part) or same:
            continue
        a_region = state_code(part) is not None or parse_place(part).country is not None
        if city_country(first) or not a_region:  # but "Rochester, New York" is one place
            return True
    return False


def parse_preferences(text: str | None) -> Preferences:
    """Read the text of `preferences.yaml`; without a file, the defaults."""
    fields = parse_yaml(text or "", "preferences.yaml")
    return validate_model(Preferences, fields, "preferences.yaml")


def shown_values(preferences: Preferences) -> dict[str, str]:
    """Return what the form shows, by field name. A ticked box is "yes"."""
    hard = preferences.hard_constraints
    values = {name: "\n".join(map(one_line, getattr(hard, name))) for name in LISTS}
    values |= {name: "yes" if getattr(hard, name) else "" for name in MODES}
    values["min_salary_usd"] = str(hard.min_salary_usd or "")
    values["work_authorization"] = preferences.work_authorization or ""
    values["weekly_time_budget_hours"] = f"{preferences.weekly_time_budget_hours:g}"
    return values


def read_pay(text: str) -> int | None:
    """Read "90000", "$90,000" or "90k"; None if it isn't a believable yearly amount."""
    found = _PAY.fullmatch(text)
    if found is None or len(text) > 20:
        return None
    pay = int(found[1].replace(",", "")) * (1000 if found[2] else 1)
    return pay if 1000 <= pay <= 10_000_000 else None


def read_hours(text: str) -> float | None:
    """Read a number of hours from 0 to 80, without the 0."""
    hours = float(text) if re.fullmatch(r"\d{1,3}(\.\d{1,2})?", text) else 0.0
    return hours if 0 < hours <= 80 else None


def read_changes(
    original: str | None, typed: dict[str, str]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Compare what was `typed` with the file; return the changes to make, and the mistakes."""
    preferences = parse_preferences(original)
    shown = shown_values(preferences)
    many = (*LISTS, *ASKED.values())
    typed = {k: many_lines(v) if k in many else one_line(v) for k, v in typed.items()}
    now = shown | typed
    changes: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for name in ORDER:
        text = now[name]
        if text == shown[name]:
            continue
        value: Any = None
        if name in LISTS:
            known = getattr(preferences.hard_constraints, name)
            # "Boston, MA" and "Acme, Inc." are one item each.
            value = split_items(text, known, commas=name == "excluded_title_words")
            new = [item for item in value if item not in known]
            # Asked once: a name may really have such commas, so the same text saves the next time.
            asked = many_lines(typed.get(ASKED.get(name, ""), "")) == text
            several = next((item for item in new if _looks_like_several(name, item)), None)
            if several and not asked:
                errors[name] = (
                    f"\u201c{several}\u201d looks like several. Put each on its own line, or press "
                    "Save again if it is one."
                )
            too_long = any(len(item) > MAX_LINE and item not in known for item in value)
            if too_long or len(value) > max(MAX_ITEMS, len(known)):
                errors[name] = f"Up to {MAX_ITEMS} lines of {MAX_LINE} characters fit here."
        elif name in MODES:
            value = bool(text)
        elif name == "min_salary_usd" and text:
            value = read_pay(text)
            if value is None:
                errors[name] = "Write the pay for a whole year, such as 90000."
        elif name == "weekly_time_budget_hours":
            value = read_hours(text)
            if value is None:
                errors[name] = "Write a number of hours, more than 0 and up to 80."
        elif name == "work_authorization" and text:
            value = text
            if text not in dict(AUTHORIZATIONS):
                errors[name] = "Choose one from the list."
        changes[_IN_FILE.get(name, name)] = value
    if not any(now[name] for name in MODES) and any(shown[name] for name in MODES):
        errors["remote_ok"] = "Choose at least one, or every job is filtered out."
    return changes, dict(sorted(errors.items(), key=lambda item: ORDER.index(item[0])))


def _reasons(session: Session, before: str | None, after: str) -> list[str]:
    """Say why this change makes the next nightly run score jobs again."""
    try:
        doc = load_profile_doc()
    except ProfileFileError:
        doc = None
    if doc is None:
        return []  # nothing is scored without a profile
    old = parse_preferences(before) if before is not None else None
    return rescore_reasons(session, (doc, old), (doc, parse_preferences(after)))


RULES = FileForm(preferences_path, read_changes, edited_preferences, _reasons)


def open_form() -> FormPage:
    """Read `preferences.yaml` for the form. Raises `ProfileFileError` if it can't be read."""
    text = read_text(preferences_path())
    return FormPage(shown_values(parse_preferences(text)), version_of(text))


def read_typed(body: bytes) -> dict[str, str]:
    """Return the fields of a posted form that belong to this form.

    A browser leaves out boxes that aren't ticked; "modes" says that the form had them.
    """
    form = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
    typed = {name: form[name][0] for name in (*ORDER, *ASKED.values()) if name in form}
    if "modes" in form:
        typed |= {name: typed.get(name, "") for name in MODES}
    return typed
