"""Change the profile files for the user, keeping everything they didn't change (CH-298, ADR-0053).

The Profile page's forms use this. Three promises:

- **Nothing is lost.** Comments, notes, and fields the form doesn't show stay as they were, and the
  file as it was before the change is kept beside it (`profile.md.before-<time>`).
- **Nothing is overwritten by surprise.** A save names the version of the file its form was filled
  from. If the file is different by now, `FileChanged` is raised and nothing is written.
- **Whole or not at all.** The new text is read back and checked before it replaces the old one.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any

from careerhub.core.files import free_backup_name, write_private
from careerhub.core.yamlfile import edit_yaml_text
from careerhub.profile.files import (
    ProfileFileError,
    parse_profile_doc,
    parse_yaml,
    read_profile_text,
    split_profile,
    validate_model,
)
from careerhub.profile.models import Preferences, ProfileDoc

#: The version of a file that doesn't exist yet.
NO_FILE = "new"
#: Held while a file is compared and written, so that two saves can't both pass the comparison.
_SAVING = Lock()


class FileChanged(Exception):
    """The file is no longer the one the form was filled from, so nothing was written."""


def read_text(path: Path) -> str | None:
    """Return the text of a profile file, or None if there is no such file."""
    return read_profile_text(path) if path.exists() else None


def version_of(text: str | None) -> str:
    """Return a short fingerprint of a file's text: any change to the file changes it."""
    return NO_FILE if text is None else hashlib.sha256(text.encode()).hexdigest()


def edited_profile(original: str | None, changes: Mapping[str, Any]) -> str:
    """Return the text of `profile.md` with `changes` made and all else as it was.

    `changes` maps field names to new values; a value of None removes the field. "about" is the
    free text below the fields.
    """
    front, body = split_profile(original) if original is not None else ("", "")
    before = parse_yaml(front, "profile.md")
    fields = dict(before)
    for name, value in changes.items():
        if name == "about":
            body = f"{value}\n" if value else ""
        elif value is None:
            fields.pop(name, None)
        else:
            fields[name] = value
    if original is not None and fields == before and "about" not in changes:
        return original
    if fields != before:  # otherwise not even its spacing changes
        front = edit_yaml_text(front, fields).rstrip()
    text = f"---\n{front}\n---\n{body}"
    expected = validate_model(ProfileDoc, {**fields, "about": body.strip()}, "profile.md")
    if parse_profile_doc(text) != expected:
        raise ProfileFileError("profile.md could not be changed safely, so it was left alone.")
    return text


def edited_preferences(original: str | None, changes: Mapping[str, Any]) -> str:
    """Return the text of `preferences.yaml` with `changes` made and all else as it was.

    `changes` maps names such as "hard_constraints.locations" to new values; None removes one.
    """
    before = parse_yaml(original or "", "preferences.yaml")
    fields = copy.deepcopy(before)
    for name, value in changes.items():
        group, _, last = name.rpartition(".")
        if group and fields.get(group) is None:  # also a heading with nothing under it
            fields[group] = {}
        holder = fields[group] if group else fields
        if value is None:
            if last in holder:  # emptied, not deleted: the comments around it stay
                holder[last] = None
        else:
            holder[last] = value
    if fields == before and original is not None:
        return original
    text = edit_yaml_text(original, fields)
    expected = validate_model(Preferences, fields, "preferences.yaml")
    if validate_model(Preferences, parse_yaml(text, "preferences.yaml"), "") != expected:
        raise ProfileFileError("preferences.yaml could not be changed safely, so it was left alone")
    return text


def save(path: Path, version: str, edit: Callable[[str | None], str], when: datetime) -> None:
    """Replace the file at `path` with `edit(its text)`, keeping a copy of the old one beside it.

    Raises `FileChanged` when the file is not `version` any more, and `OSError` when it can't be
    written; in both cases the file is as it was.
    """
    with _SAVING:
        original = read_text(path)
        if version_of(original) != version:
            raise FileChanged
        text = edit(original)
        if text == original:
            return
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if original is not None:
            write_private(free_backup_name(path, when), original)
        write_private(path, text)
