"""Decide when a change to the profile is big enough to re-score and re-tailor jobs (CH-115).

Scoring costs money, so a fixed typo or a reworded sentence should not re-score every job. The last
scoring run's profile is kept as a normalized snapshot (`profile/scored-snapshot.json`, private, in
the data folder). Each night the current profile is compared with that snapshot:

- **Lists** (education, skills, interests, preferences such as locations and dates): an item added
  or removed, or changed by more than `typo_distance` letters, is a meaningful change.
- **Free text** (About, accepted resume facts): meaningful once at least `free_percent` of the words
  have changed since the snapshot. Small edits add up because the snapshot only moves when a
  meaningful change is found.

- **The scoring rubric**: any change to a criterion counts, even when its `version` wasn't raised by
  hand (CH-285).

A meaningful change moves the snapshot forward and raises its `epoch`; scoring and tailoring put the
epoch, not the profile text, in their input hash. `hub score --all` raises the epoch by hand,
and `forced` is kept in the file until the next run so `hub profile show` can say so.
"""

from __future__ import annotations

import json
import os
import re
import time
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from careerhub.core.files import write_private
from careerhub.core.paths import data_dir

SNAPSHOT_FILENAME = "scored-snapshot.json"
_NOT_WORD = re.compile(r"[^\w\s+#]")  # "+" and "#" stay: C, C++ and C# are different skills
#: Up to this many changed words, a changed word that is only a typo fix doesn't count (CH-305).
_FEW_WORDS = 100
LIST_LABELS = {
    "education": "education",
    "skills": "skills",
    "interests": "interests",
    "preferences": "preferences (locations, work modes, dates, salary)",
}


def snapshot_path() -> Path:
    """Return where the snapshot is stored (it may not exist)."""
    return data_dir() / "profile" / SNAPSHOT_FILENAME


def normalize(text: str) -> str:
    """Lowercase, drop punctuation (not + or #), and collapse spaces: formatting is not a change."""
    return " ".join(_NOT_WORD.sub(" ", text.lower()).split())


def build_snapshot(
    education: Sequence[str],
    skills: Sequence[str],
    interests: Sequence[str],
    preferences: Sequence[str],
    about: str,
    facts: str,
    rubric: Sequence[str] | None = None,
) -> dict[str, list[str]]:
    """Normalize the profile into lists of items (sorted) and lists of words (kept in order)."""
    lists = {
        "education": education,
        "skills": skills,
        "interests": interests,
        "preferences": preferences,
    }
    snapshot = {
        name: sorted({n for n in map(normalize, items) if n}) for name, items in lists.items()
    }
    snapshot["about_words"] = normalize(about).split()
    snapshot["facts_words"] = normalize(facts).split()
    if rubric is not None:  # not normalized: "more than 50" and "< 50" must differ, signs and all
        snapshot["rubric"] = sorted(" ".join(item.split()) for item in rubric)
    return snapshot


def edit_distance(a: str, b: str) -> int:
    """Return the number of single-letter edits that turn `a` into `b` (Levenshtein).

    Two neighbouring letters the wrong way round ("Leanring") are one edit.
    """
    earlier: list[int] = []
    previous = list(range(len(b) + 1))
    for i, ch_a in enumerate(a, start=1):
        row = [i]
        for j, ch_b in enumerate(b, start=1):
            row.append(min(previous[j] + 1, row[j - 1] + 1, previous[j - 1] + (ch_a != ch_b)))
            if i > 1 and j > 1 and (ch_a, a[i - 2]) == (b[j - 2], ch_b):
                row[j] = min(row[j], earlier[j - 2] + 1)
        earlier, previous = previous, row
    return previous[-1]


def _without_accents(text: str) -> str:
    split = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in split if not unicodedata.combining(ch))


def same_item(a: str, b: str, typo_distance: int) -> bool:
    """Say whether two list items are the same up to a typo.

    Short items must match exactly ("R" and "Go", "AWS" and "iOS" are different skills), the allowed
    edits grow with length (about one per four letters, at most `typo_distance`), and any change in
    the numbers (a salary, a year, a date) makes it a different item. The same goes
    for each word of a longer item: "BS Physics" and "MS Physics" are different degrees (CH-329).
    """
    a, b = _without_accents(a), _without_accents(b)  # "São Paulo" typed as "Sao Paulo"
    if a == b:
        return True
    if re.findall(r"\d+", a) != re.findall(r"\d+", b):
        return False
    allowed = min(typo_distance, (min(len(a), len(b)) - 1) // 4)
    if allowed <= 0 or edit_distance(a, b) > allowed:
        return False
    words = a.split(), b.split()
    if len(words[0]) == 1 or len(words[0]) != len(words[1]):
        return True
    return all(same_item(one, two, typo_distance) for one, two in zip(*words, strict=True))


def _list_changes(old: Sequence[str], new: Sequence[str], typo_distance: int) -> tuple[int, int]:
    """Count items added and removed, treating a typo-sized change as the same item."""
    unmatched = list(new)
    removed = 0
    for item in old:
        match = next((n for n in unmatched if same_item(item, n, typo_distance)), None)
        if match is None:
            removed += 1
        else:
            unmatched.remove(match)
    return len(unmatched), removed


def _without_skills(snapshot: Mapping[str, list[str]]) -> list[str]:
    """Return the words of the resume facts without their "More skills: ..." line.

    That line has only the skills that `profile.md` doesn't, so copying one there takes it out.
    Skills are compared on their own, as a list, and must not count twice (CH-347). In projects,
    jobs and courses every word counts, also one that is a skill.
    """
    words = snapshot.get("facts_words", [])
    heading = ["more", "skills"]
    start = next((i for i in range(len(words)) if words[i : i + 2] == heading), None)
    if start is None:
        return list(words)
    skills = sorted((item.split() for item in snapshot.get("skills", [])), key=len, reverse=True)
    end = start + 2
    while skill := next((s for s in skills if words[end : end + len(s)] == s), None):
        end += len(skill)
    return [*words[:start], *words[end:]]


def _word_change_percent(
    old: Sequence[str], new: Sequence[str], typo_distance: int, size: int
) -> float:
    """Return how many words changed, as a percent of `size`, the length of the whole old text.

    It is 100 if there was no old text.
    """
    if not old and not new:
        return 0.0
    if not old:
        return 100.0
    before, after = Counter(old), Counter(new)
    added, removed = list((after - before).elements()), list((before - after).elements())
    changed = max(len(added), len(removed))
    if changed <= _FEW_WORDS:  # comparing every pair of words takes too long for a rewritten text
        changed = max(_list_changes(removed, added, typo_distance))
    return 100.0 * changed / size


def meaningful_changes(
    old: Mapping[str, list[str]],
    new: Mapping[str, list[str]],
    typo_distance: int,
    free_percent: float,
) -> list[str]:
    """Return plain-words reasons the profile changed enough to re-score (empty if it did not)."""
    reasons: list[str] = []
    for name, label in LIST_LABELS.items():
        added, removed = _list_changes(old.get(name, []), new.get(name, []), typo_distance)
        if added or removed:
            parts = [f"{n} {what}" for n, what in ((added, "added"), (removed, "removed")) if n]
            reasons.append(f"{label}: {' and '.join(parts)}")
    about = old.get("about_words", []), new.get("about_words", [])
    facts = _without_skills(old), _without_skills(new)
    for (before, after), name, label in (
        (about, "about_words", "About"),
        (facts, "facts_words", "accepted resume facts"),
    ):
        percent = _word_change_percent(before, after, typo_distance, len(old.get(name, [])))
        if percent >= free_percent and percent > 0:
            reasons.append(f"{label}: about {percent:.0f}% of the words changed")
    if "rubric" in old and "rubric" in new and old["rubric"] != new["rubric"]:
        reasons.append("the scoring rubric changed")
    return reasons


@dataclass(frozen=True)
class Fingerprint:
    """The result of comparing the profile with the last scoring run's snapshot."""

    epoch: int
    reasons: list[str] = field(default_factory=list)
    first_run: bool = False

    @property
    def changed(self) -> bool:
        """Say whether jobs will be re-scored because of the profile."""
        return bool(self.reasons) or self.first_run


def _load(path: Path) -> dict[str, object] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("epoch"), int) else None


def check(
    current: Mapping[str, list[str]],
    typo_distance: int,
    free_percent: float,
    save: bool = True,
    path: Path | None = None,
) -> Fingerprint:
    """Compare `current` with the stored snapshot and return the epoch scoring should use.

    With `save=True` (the nightly run) a meaningful change moves the snapshot forward and raises the
    epoch; with `save=False` (`hub profile show`) nothing is written, and the result says what would
    happen. The first run stores the snapshot and starts the epoch at the current time, so an epoch
    is never reused if the file is lost or damaged.
    """
    path = path or snapshot_path()
    stored = _load(path)
    if stored is None:
        start = int(time.time())
        if save:
            _write(path, current, start)
        return Fingerprint(start, [], first_run=True)
    epoch = int(str(stored["epoch"]))
    old = stored.get("snapshot")
    old_map = {k: [str(x) for x in v] for k, v in old.items()} if isinstance(old, dict) else {}
    reasons = meaningful_changes(old_map, current, typo_distance, free_percent)
    if save:
        if reasons:
            epoch += 1
            _write(path, current, epoch)
        elif stored.get("forced") or ("rubric" in current and "rubric" not in old_map):
            # the forced epoch is used now; a snapshot from before CH-285 gets a rubric to compare
            added = {"rubric": current["rubric"]} if "rubric" in current else {}
            _write(path, {**added, **old_map}, epoch)
    elif stored.get("forced"):
        reasons = ["you asked for it (`hub score --all`)", *reasons]
    return Fingerprint(epoch + (0 if save else bool(reasons)), reasons)


def force_rescore(path: Path | None = None) -> int | None:
    """Raise the epoch so every job is scored again (`hub score --all`); return the new epoch.

    Returns None when nothing has been scored yet (the first run scores everything anyway).
    """
    path = path or snapshot_path()
    stored = _load(path)
    if stored is None:
        return None
    snapshot = stored.get("snapshot")
    epoch = int(str(stored["epoch"])) + 1
    _write(path, snapshot if isinstance(snapshot, dict) else {}, epoch, forced=True)
    return epoch


def _write(path: Path, snapshot: Mapping[str, object], epoch: int, forced: bool = False) -> None:
    """Write the file whole or not at all (a crash must not leave half a file)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = {"epoch": epoch, "snapshot": snapshot, **({"forced": True} if forced else {})}
    temporary = path.with_name(path.name + ".tmp")
    write_private(temporary, json.dumps(data, indent=1) + "\n")
    os.replace(temporary, path)
