"""Finds and reads the profile files in the data folder.

Layout (under the data folder from `careerhub.core.paths`)::

    profile/profile.md          front matter (YAML) between --- lines, then free text
    profile/preferences.yaml    hard constraints, timeline, weekly time budget

A file that doesn't exist is not an error: the loaders return None and the caller reports it. A
file that exists but is malformed raises `ProfileFileError`, naming the fields that are wrong and
never their values, since values are personal.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from careerhub.core.paths import data_dir
from careerhub.core.yamlfile import RepeatedField, load_yaml
from careerhub.profile.models import Preferences, ProfileDoc

PROFILE_DIRNAME = "profile"
PROFILE_DOC_FILENAME = "profile.md"
PREFERENCES_FILENAME = "preferences.yaml"

# Front matter: a leading "---" line, YAML, a closing "---" line, then the body. Some editors put an
# invisible mark (U+FEFF) or an empty line first (CH-344).
_FRONT_MATTER = re.compile(
    r"\A\ufeff?(?:[ \t]*\n)*---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)(.*)\Z", re.DOTALL
)


class ProfileFileError(Exception):
    """A profile file exists but can't be used. The message never contains file contents."""


def profile_doc_path() -> Path:
    """Return where `profile.md` should be (it may not exist)."""
    return data_dir() / PROFILE_DIRNAME / PROFILE_DOC_FILENAME


def preferences_path() -> Path:
    """Return where `preferences.yaml` should be (it may not exist)."""
    return data_dir() / PROFILE_DIRNAME / PREFERENCES_FILENAME


def read_profile_text(path: Path) -> str:
    """Read a profile file as UTF-8; text that is not valid UTF-8 is a `ProfileFileError`."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ProfileFileError(f"{path.name} is not valid UTF-8 text.") from None


def split_profile(text: str, filename: str = PROFILE_DOC_FILENAME) -> tuple[str, str]:
    """Split the text of `profile.md` into its YAML fields and the free text below them."""
    match = _FRONT_MATTER.match(text)
    if match is None:
        raise ProfileFileError(
            f"{filename} must start with a line of three dashes, YAML fields, "
            "then another line of three dashes."
        )
    return match.group(1), match.group(2)


def parse_profile_doc(text: str, filename: str = PROFILE_DOC_FILENAME) -> ProfileDoc:
    """Read the text of `profile.md`."""
    front, body = split_profile(text, filename)
    above = text[: text.find("---")].count("\n") + 1  # so a line number is the file's own
    fields = parse_yaml("\n" * above + front, filename)
    fields["about"] = body.strip()
    return validate_model(ProfileDoc, fields, filename)


def load_profile_doc(path: Path | None = None) -> ProfileDoc | None:
    """Read `profile.md`. Returns None if the file doesn't exist."""
    path = path or profile_doc_path()
    return parse_profile_doc(read_profile_text(path), path.name) if path.exists() else None


def load_preferences(path: Path | None = None) -> Preferences | None:
    """Read `preferences.yaml`. Returns None if the file doesn't exist."""
    path = path or preferences_path()
    if not path.exists():
        return None
    return validate_model(Preferences, parse_yaml(read_profile_text(path), path.name), path.name)


def parse_yaml(text: str, filename: str) -> dict[str, Any]:
    """Parse YAML safely into a dict (an empty file is an empty dict)."""
    try:
        data = load_yaml(text)
    except yaml.YAMLError as error:
        line = getattr(getattr(error, "problem_mark", None), "line", None)
        where = f" (line {line + 1})" if isinstance(line, int) else ""
        if isinstance(error, RepeatedField):
            raise ProfileFileError(
                f"{filename} has {error.name!r} twice{where}: put everything under one of them."
            ) from None
        raise ProfileFileError(f"{filename} is not valid YAML{where}.") from None
    except ValueError:  # PyYAML builds dates itself, and 2027-06-31 isn't one
        raise ProfileFileError(
            f"{filename} has a value that can't be read, such as a date that doesn't exist."
        ) from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ProfileFileError(f"{filename} must contain named fields, not a list or a value.")
    return {str(key): value for key, value in data.items()}


def validate_model[ModelT: BaseModel](
    model: type[ModelT], fields: dict[str, Any], filename: str
) -> ModelT:
    """Build `model` from `fields`, reporting problems by field name only."""
    try:
        return model.model_validate(fields)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in error.errors(include_input=False)
        )
        raise ProfileFileError(f"{filename} has invalid fields: {problems}") from None
