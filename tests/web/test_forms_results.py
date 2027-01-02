"""What the two Profile forms save: gaps found by breaking the code. Invented data only."""

from __future__ import annotations

from datetime import date

import pytest

from careerhub.profile.edit import edited_profile
from careerhub.profile.files import parse_profile_doc
from careerhub.web.profile_form import read_changes, split_items
from careerhub.web.rules_form import read_hours

PROFILE = """---
name: Ann Example
education:
  - school: Tufts University
    degree: BS Biology  # the first one
    graduation: 2027-05-15
skills: [Python]
---
"""


def test_an_emptied_graduation_date_is_taken_out_of_the_file() -> None:
    before = parse_profile_doc(PROFILE).education[0].graduation
    assert before == date(2027, 5, 15)
    changes, errors = read_changes(PROFILE, {"graduation_0": ""})
    after = edited_profile(PROFILE, changes)
    assert errors == {} and "# the first one" in after
    (school,) = parse_profile_doc(after).education
    assert (school.school, school.graduation) == ("Tufts University", None)


def test_one_skill_typed_in_two_ways_is_saved_once() -> None:
    assert split_items("Python, python, SQL\nPYTHON", ["Python"]) == ["Python", "SQL"]


@pytest.mark.parametrize(
    ("typed", "hours"), [("0", None), ("0.5", 0.5), ("80", 80.0), ("80.5", None), ("100", None)]
)
def test_the_hours_a_week_go_up_to_eighty(typed: str, hours: float | None) -> None:
    assert read_hours(typed) == hours
