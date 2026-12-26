"""What a review of the profile forms found (CH-314). Invented files."""

from __future__ import annotations

from datetime import UTC, date, datetime
from urllib.parse import urlencode

import pytest
import test_profile_tab
import test_rules_form
from a11y import check_page
from sqlalchemy.orm import Session
from test_profile_form import boxes, copies, opened, profile_path, scored_already, send
from test_profile_tab import web
from test_reactions import post

from careerhub.core.yamlfile import edit_yaml_text
from careerhub.profile.edit import edited_preferences
from careerhub.web import profile_form
from careerhub.web.profile_form import read_date
from careerhub.web.rules_form import read_changes

session = test_profile_tab.session  # the fixture
PAY = "hard_constraints.min_salary_usd"


@pytest.mark.parametrize(
    ("field", "typed"),
    [
        ("locations", "Boston, New York, Austin"),
        ("locations", "Boston, New York"),
        ("locations", "San Francisco, Seattle"),
        ("locations", "Boston, MA, New York, NY"),
        ("locations", "London, Paris"),
        ("excluded_companies", "Acme, Globex"),
    ],
)
def test_several_on_one_line_are_a_mistake_not_one_item(field: str, typed: str) -> None:
    assert "own line" in read_changes(None, {field: typed})[1][field]


@pytest.mark.parametrize(
    ("field", "typed"),
    [
        ("locations", "Boston, MA"),
        ("locations", "Boston, MA, USA"),
        ("locations", "Rochester, New York"),
        ("locations", "New York, New York"),
        ("locations", "Brooklyn, New York"),
        ("locations", "Seattle, Washington"),
        ("locations", "Munich, Bavaria, Germany"),
        ("locations", "London, UK\nToronto, Ontario, Canada"),
        ("locations", "Singapore, Singapore"),
        ("excluded_companies", "Acme, Inc."),
        ("excluded_companies", "Globex, L.L.C."),
        ("excluded_companies", "University of California, Berkeley"),
        ("excluded_companies", "Anthropic, PBC"),
        ("excluded_companies", "Acme, B.V."),
        ("excluded_companies", "Acme, S.r.l."),
        ("excluded_companies", "Acme, Pte. Ltd."),
        ("excluded_companies", "Cravath, Swaine and Moore"),
        ("locations", "Boston, MA, Remote"),
        ("locations", "New York, NY, 10001"),
        ("locations", "Palo Alto, San Francisco Bay Area"),
        ("locations", "Accra, Greater Accra, Ghana"),
        ("excluded_companies", "Skadden, Arps, Slate, Meagher & Flom LLP"),
    ],
)
def test_one_item_with_commas_is_fine(field: str, typed: str) -> None:
    changes, errors = read_changes(None, {field: typed})
    assert not errors and list(changes.values()) == [typed.split("\n")]


def test_a_line_already_in_the_file_is_left_alone() -> None:
    original = 'hard_constraints:\n  locations: ["Boston, New York"]\n'
    typed = {"locations": "Boston, New York\nAustin, TX"}
    assert not read_changes(original, typed)[1]


@pytest.mark.parametrize("last", ["onsite_ok: true", "locations:\n    - Boston, MA"])
def test_a_new_setting_goes_above_the_next_sections_comment(last: str) -> None:
    original = f"hard_constraints:\n  {last}\n\n# Countries where I can work\nwork_rights: [US]\n"
    text = edited_preferences(original, {PAY: 90000})
    assert text == original.replace(last, f"{last}\n  min_salary_usd: 90000")


def test_a_note_above_the_opening_line_stays() -> None:
    original = "# my rules\n\n---\nhard_constraints:\n  onsite_ok: true # yes\n"
    text = edited_preferences(original, {PAY: 90000})
    assert text == original + "  min_salary_usd: 90000\n"


def test_comments_inside_a_list_that_did_not_change_stay() -> None:
    places = "[\n    Boston, # a\n    New York, # b\n  ]"
    original = f"hard_constraints:\n  locations: {places}\n  onsite_ok: true\n"
    text = edited_preferences(original, {PAY: 90000})
    assert text == original + "  min_salary_usd: 90000\n"
    changed = edit_yaml_text(original, {"hard_constraints": {"locations": ["Boston"]}})
    assert "New York" not in changed


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("15 May 2027", date(2027, 5, 15)),
        ("May 15, 2027", date(2027, 5, 15)),
        ("Sep 3 2027", date(2027, 9, 3)),
        ("15 Sept 2027", date(2027, 9, 15)),
        ("15th May 2027", date(2027, 5, 15)),
        ("2027-05-15", date(2027, 5, 15)),
        ("May 2027", date(2027, 5, 1)),
        ("Spring 2027", date(2027, 5, 1)),
        ("2027-05", date(2027, 5, 1)),
        ("31 June 2027", None),
        ("2027", None),
    ],
)
def test_the_day_of_a_graduation_date_is_kept(typed: str, expected: date | None) -> None:
    assert read_date(typed) == expected


def test_the_cost_warning_is_announced_and_the_copy_has_local_time(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = profile_path(session)
    scored_already()
    client = web(session)
    evening = datetime(2026, 12, 26, 1, 30, tzinfo=UTC)  # Dec 25, 8:30 p.m. in New York
    monkeypatch.setattr(profile_form, "utcnow", lambda: evening)
    status, page = send(client, opened(client) | {"interests": "robotics, health"})
    assert status == 200 and "Not saved yet: Edit about you" in page
    assert 'role="alert" tabindex="-1" autofocus' in page
    assert send(client, boxes(page))[0] == 303
    assert [copy.name[:31] for copy in copies(path)] == ["profile.md.before-20261225-2030"]


def test_a_line_that_looks_like_several_saves_the_second_time(session: Session) -> None:
    path = test_rules_form.rules_path(session)
    client = web(session)
    fields = test_rules_form.boxes(client.get("/profile/rules").text)
    fields["excluded_companies"] = "Acme, Globex"
    first = post(client, "/profile/rules", urlencode(fields))
    assert "press Save again if it is one" in first.text and check_page(first.text) == []
    assert "Globex" not in path.read_text()
    changed = test_rules_form.boxes(first.text) | {"excluded_companies": "Acme, Initech"}
    assert "looks like several" in post(client, "/profile/rules", urlencode(changed)).text
    again = test_rules_form.boxes(first.text)
    assert post(client, "/profile/rules", urlencode(again)).status_code == 303
    assert "Acme, Globex" in path.read_text()


def test_a_commented_out_option_stays_in_its_section() -> None:
    original = "hard_constraints:\n  locations:\n    - Boston\n    # - Chicago\n\n# the week\n"
    kept, rest = original.split("\n\n")
    text = edited_preferences(original, {"weekly_time_budget_hours": 5})
    assert text == f"{kept}\nweekly_time_budget_hours: 5\n\n{rest}"
    text = edited_preferences(original, {PAY: 90000})
    assert "    # - Chicago\n  min_salary_usd: 90000\n" in text and "# the week" in text


def test_an_anchor_inside_a_list_with_comments_keeps_the_other_comments() -> None:
    original = "# top\na: &x one\nplaces: [\n  *x, # q\n  two\n]\nb: 1\n"
    assert "# top" in edit_yaml_text(original, {"a": "one", "places": ["one", "two"], "b": 2})


def test_the_second_question_does_not_bring_back_the_first(session: Session) -> None:
    """A line that looks like several, a mistake elsewhere and the cost warning: each asked once."""
    path = test_rules_form.rules_path(session)
    scored_already()
    client = web(session)
    fields = test_rules_form.boxes(client.get("/profile/rules").text)
    fields |= {"locations": "Boston, Austin", "min_salary_usd": "12"}
    first = post(client, "/profile/rules", urlencode(fields)).text
    assert "looks like several" in first and "whole year" in first
    second = post(client, "/profile/rules", urlencode(test_rules_form.boxes(first))).text
    assert "looks like several" not in second and "whole year" in second
    fixed = test_rules_form.boxes(second) | {"min_salary_usd": "90000"}
    third = post(client, "/profile/rules", urlencode(fixed)).text
    assert "Not saved yet" in third and "looks like several" not in third
    assert (
        post(client, "/profile/rules", urlencode(test_rules_form.boxes(third))).status_code == 303
    )
    assert "Boston, Austin" in path.read_text()
