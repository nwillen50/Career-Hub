"""Editing keeps the user's comments where they were (CH-298)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from careerhub.core.yamlfile import edit_yaml_text
from careerhub.profile.edit import edited_preferences, edited_profile

RULES = """# top
hard_constraints:
  locations:
    - Boston, MA
    - New York, NY

  # pay: do not go lower
  min_salary_usd: 90000

  # companies I left
  excluded_companies: [Acme]

# visa: OPT until 2028
work_authorization: needs_sponsorship

# weekly: exams in May
weekly_time_budget_hours: 6
"""
PLACES = "hard_constraints.locations"
PROFILE = """---
name: Jane
education:
  - school: One
    degree: BS
    graduation: 2027-05-15
  # the second one
  - school: Two
    degree: MS
# what I can defend
skills:  # in interviews
  - Go
# mine
interests: [x]  # y
---"""


def comments(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip().startswith("#")]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("hard_constraints.min_salary_usd", None),
        ("work_authorization", None),
        (PLACES, ["Boston, MA"]),
        (PLACES, ["New York, NY"]),
        (PLACES, ["Rome"]),
        (PLACES, []),
        ("hard_constraints.excluded_companies", []),
    ],
)
def test_removing_a_value_keeps_every_comment(name: str, value: object) -> None:
    assert comments(edited_preferences(RULES, {name: value})) == comments(RULES)


def test_an_added_item_goes_above_the_next_settings_comment() -> None:
    text = edited_preferences(RULES, {PLACES: ["Boston, MA", "New York, NY", "Rome"]})
    assert text == RULES.replace("York, NY\n", "York, NY\n    - Rome\n")


def test_emptying_parts_of_the_profile_keeps_the_other_comments() -> None:
    one, two = {"school": "One", "degree": "BS"}, {"school": "Two", "degree": "MS"}
    for changes in ({"skills": []}, {"education": [{**one, "graduation": None}, two]},
                    {"education": [{**one, "graduation": date(2027, 5, 15)}]},
                    {"education": [two]}):  # fmt: skip
        text = edited_profile(PROFILE, changes)
        assert comments(text) == comments(PROFILE) and "interests: [x]  # y" in text, changes
    assert edited_profile(PROFILE, {}) == PROFILE  # without a line end at the end, too


def test_a_file_with_only_comments_keeps_them() -> None:
    original = "# just notes\n# min_salary_usd: 90000\n"
    assert edited_preferences(original, {PLACES: ["Rome"]}).startswith(original)


def test_emptying_a_list_in_the_starter_file_keeps_the_comments() -> None:
    starter = Path(__file__).parents[2] / "docs/examples/preferences.yaml"
    text = starter.read_text(encoding="utf-8")
    for name in ("work_rights", "hard_constraints.excluded_title_words"):
        assert comments(edited_preferences(text, {name: []})) == comments(text), name


def test_an_added_school_is_not_split_by_the_next_comment() -> None:
    text = PROFILE + "\n"
    one = {"school": "One", "degree": "BS", "graduation": date(2027, 5, 15)}
    schools = [one, {"school": "Two", "degree": "MS"}, {"school": "Three", "degree": "PhD"}]
    added = "degree: MS\n  - school: Three\n    degree: PhD\n"
    assert edited_profile(text, {"education": schools}) == text.replace("degree: MS\n", added)


def test_a_first_item_goes_above_the_next_comment() -> None:
    text = "excluded: 1\nskills: []  # none yet\n# hours\nhours: 5\n"
    edited = edit_yaml_text(text, {"excluded": 1, "skills": ["Go"], "hours": 5})
    assert edited.index("Go") < edited.index("# hours")
