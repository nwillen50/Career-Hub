"""Changing profile.md for the user without losing anything (CH-298)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from careerhub.profile.edit import NO_FILE, FileChanged, edited_profile, read_text, save, version_of
from careerhub.profile.files import ProfileFileError, load_profile_doc, parse_profile_doc

NOW = datetime(2026, 12, 25, 5, 0, tzinfo=UTC)
PROFILE = """---
# my notes
name:   Jane Sample
education:
  - {school: Example University, degree: BS Physics}  # on time
skills: [Python]
---

I like building things.
"""


def test_only_the_changed_field_changes() -> None:
    text = edited_profile(PROFILE, {"skills": ["Python", "SQL"]})
    assert text == PROFILE.replace("[Python]", "[Python, SQL]").replace("name:   J", "name: J")
    assert edited_profile(PROFILE, {}) == PROFILE  # not even the spacing
    assert edited_profile(PROFILE, {"about": "New."}) == PROFILE.partition("\n\n")[0] + "\nNew.\n"


def test_a_field_can_be_taken_out_and_a_file_started() -> None:
    assert "skills" not in edited_profile(PROFILE, {"skills": None})
    fields = {"name": "yes: no", "about": "---\nrobots"}
    school = {"school": "U", "degree": "BS", "graduation": date(2027, 5, 1)}
    doc = parse_profile_doc(edited_profile(None, {**fields, "education": [school]}))
    assert (doc.name, doc.about, doc.education[0].graduation) == (
        *fields.values(),
        date(2027, 5, 1),
    )


def test_a_file_or_a_change_that_is_not_valid_is_refused() -> None:
    typo = PROFILE.replace("skills", "skils")
    for original in (typo, "no fields", None):
        with pytest.raises(ProfileFileError):
            edited_profile(original, {"skills": ["Go"]})


def test_save_keeps_a_copy_and_refuses_a_file_that_changed(tmp_path: Path) -> None:
    path = tmp_path / "new" / "profile.md"
    assert read_text(path) is None
    save(path, NO_FILE, lambda text: edited_profile(text, {"name": "Jane"}), NOW)
    first = path.read_text(encoding="utf-8")
    with pytest.raises(FileChanged):  # it exists now
        save(path, NO_FILE, lambda text: PROFILE, NOW)
    for _ in range(2):  # the second save changes nothing, so it makes no copy
        save(path, version_of(read_text(path)), lambda text: PROFILE, NOW)
    copies = list(path.parent.glob("profile.md.before-*"))
    assert [copy.read_text(encoding="utf-8") for copy in copies] == [first]
    assert load_profile_doc(path) == parse_profile_doc(PROFILE)
    assert {f.stat().st_mode & 0o777 for f in (path, *copies)} == {0o600}
