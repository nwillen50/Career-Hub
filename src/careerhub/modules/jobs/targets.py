"""Target companies: the employers the user wants to follow (CH-97).

`targets.yaml` in the data folder lists companies with their sectors, an optional job-board kind
and name once known, and whether the user follows them (`enabled`). Importing a list (such as
`docs/seeds/engine-resident-companies.yaml`) adds new companies **disabled** and never changes a
company the user already has. `match_interests` finds companies whose sectors match the interests in
`profile.md`; enabling them is the user's call. Nothing here fetches anything.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from careerhub.core.files import write_private
from careerhub.core.names import company_key
from careerhub.core.paths import data_dir
from careerhub.profile.files import ProfileFileError, parse_yaml

TARGETS_FILENAME = "targets.yaml"
_WORDS = re.compile(r"[a-z0-9]+")
#: Words that carry no meaning when matching an interest to a sector.
_STOP = frozenset({"and", "of", "the", "for", "systems", "tech", "technology"})


class TargetsError(Exception):
    """A targets file can't be read. The message names the problem, never the file's contents."""


class Target(BaseModel):
    """One company the user may follow."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    sectors: list[str] = Field(default_factory=list)
    #: Where its jobs are listed, once known: "greenhouse", "lever", or "ashby".
    board_kind: Literal["greenhouse", "lever", "ashby"] | None = None
    board: str | None = Field(default=None, max_length=100)
    enabled: bool = False
    #: A job system we can't read (for example "Workday"); shown so the gap is visible.
    unsupported_ats: str | None = Field(default=None, max_length=50)
    #: The day `enable-matching` switched this company on (YYYY-MM-DD), so that run can be undone.
    matched_on: str | None = Field(default=None, max_length=10)


class TargetsFile(BaseModel):
    """The contents of a targets file."""

    model_config = ConfigDict(extra="forbid")

    targets: list[Target] = Field(default_factory=list)


def targets_path() -> Path:
    """Return where `targets.yaml` lives (it may not exist)."""
    return data_dir() / TARGETS_FILENAME


def read_targets(path: Path) -> list[Target]:
    """Read and validate a targets file (also used for seed lists)."""
    try:
        raw = parse_yaml(path.read_text(encoding="utf-8"), path.name)
        return TargetsFile.model_validate(raw).targets
    except (OSError, UnicodeDecodeError):
        raise TargetsError(f"Can't read {path.name}.") from None
    except ProfileFileError as error:  # it names the line
        raise TargetsError(str(error)) from None
    except ValidationError as error:
        fields = sorted({".".join(str(p) for p in e["loc"]) for e in error.errors()})
        raise TargetsError(
            f"{path.name} has invalid entries (fields: {', '.join(fields)})."
        ) from None


def load_targets(path: Path | None = None) -> list[Target]:
    """Load the user's targets; no file means no targets."""
    path = path or targets_path()
    return read_targets(path) if path.exists() else []


def save_targets(targets: list[Target], path: Path | None = None) -> Path:
    """Write the targets file, readable only by the user."""
    path = path or targets_path()
    data = TargetsFile(targets=targets).model_dump(mode="json", exclude_none=True)
    write_private(path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100))
    return path


def copy_targets(targets: list[Target]) -> list[Target]:
    """Copy `targets` as they are now, to compare with after a long search (`save_changes`)."""
    return [target.model_copy() for target in targets]


def save_changes(before: list[Target], after: list[Target], path: Path | None = None) -> Path:
    """Save what differs between `before` and `after`, keeping changes made to the file meanwhile.

    A search for job boards takes minutes. Saving the whole list it started with dropped a company
    followed in the browser during the search (CH-273).
    """
    # A hand-written list can hold one name twice (two boards), so the 2nd "Acme" is its own entry.
    old, now = _by_name(before), _by_name(load_targets(path))
    for key, target in _by_name(after).items():
        if key not in old:
            now.setdefault(key, target)
        elif key in now:  # not one that was removed meanwhile
            changed = {
                name: value
                for name, value in target.model_dump().items()
                if value != getattr(old[key], name)
            }
            now[key] = now[key].model_copy(update=changed)
    return save_targets(list(now.values()), path)


def _by_name(targets: list[Target]) -> dict[tuple[str, int], Target]:
    """Index `targets`, in order, by name and which entry with that name it is."""
    seen: Counter[str] = Counter()
    found = {}
    for target in targets:
        found[target.name, seen[target.name]] = target
        seen[target.name] += 1
    return found


def merge_import(existing: list[Target], incoming: list[Target]) -> tuple[list[Target], int]:
    """Add companies not already followed (matched by company key), disabled; return the count.

    A company the user already has is left exactly as it is, and repeats inside `incoming` count
    once, so importing the same list twice changes nothing.
    """
    merged = list(existing)
    seen = {company_key(t.name) for t in existing}
    added = 0
    for target in incoming:
        key = company_key(target.name)
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(target.model_copy(update={"enabled": False}))
        added += 1
    return merged, added


def _tokens(text: str) -> set[str]:
    return {w for w in _WORDS.findall(text.lower()) if w not in _STOP}


def match_reason(target: Target, interests: list[str]) -> str | None:
    """Say why `target` matches an interest, or None when it does not (CH-215).

    The company's first-listed sector is its primary one: an interest matches it when all of the
    interest's words are in it. A later sector counts only when the interest names it
    specifically: the same words, or at least two words that are all in it. So the single word
    "AI" matches a company whose main sector is applied AI, not every biotech that mentions AI.
    """
    for interest in interests:
        wanted = _tokens(interest)
        if not wanted:
            continue
        for position, sector in enumerate(target.sectors):
            words = _tokens(sector)
            if position == 0 and wanted <= words:
                return f"{interest.strip()} (main sector: {sector})"
            if position > 0 and (wanted == words or (len(wanted) >= 2 and wanted <= words)):
                return f"{interest.strip()} (also: {sector})"
    return None


def matches_interests(target: Target, interests: list[str]) -> bool:
    """Say whether the company's main sector (or a sector named specifically) fits an interest."""
    return match_reason(target, interests) is not None


def set_unsupported(targets: list[Target], name: str, ats: str) -> bool:
    """Record that `name` uses a job system we can't read; return True if no target matches."""
    found = False
    for target in targets:
        if company_key(target.name) == company_key(name):
            target.unsupported_ats = " ".join(ats.split())[:50] or None
            found = True
    return not found


def set_enabled(targets: list[Target], names: list[str], enabled: bool) -> list[str]:
    """Enable or disable the named companies; return the names that matched no target."""
    unknown = []
    for name in names:
        # A hand-written list can hold one company twice (two boards).
        matches = [t for t in targets if company_key(t.name) == company_key(name)]
        if not matches:
            unknown.append(name)
        for target in matches:
            target.enabled = enabled
            target.matched_on = None  # the user's own choice now, not the matcher's
    return unknown
