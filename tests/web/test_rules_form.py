"""Editing the rules in `preferences.yaml` from the Profile tab (CH-298)."""

from __future__ import annotations

import html
import re
from pathlib import Path
from urllib.parse import urlencode

import pytest
import test_profile_tab
from a11y import check_page
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from test_profile_form import scored_already
from test_profile_tab import web, write_files
from test_reactions import post

from careerhub.core.paths import data_dir
from careerhub.profile.edit import edited_preferences
from careerhub.profile.files import load_preferences
from careerhub.profile.models import Preferences
from careerhub.profile.readiness import missing_items
from careerhub.profile.rubric import load_rubric, starter_rubric
from careerhub.web.rules_form import read_changes, read_pay

session = test_profile_tab.session  # the fixture
RULES = """# my rules
hard_constraints:
  locations: ["Boston, MA"]  # home
  # min_salary_usd: 90000
  excluded_companies: ["Acme, Inc."]
  excluded_title_words: [senior, vice president]
  location_aliases: {"Boston, MA": [the hub]}
work_rights: [US]
timeline: {earliest_start: 2027-06-01}
weekly_time_budget_hours: 6
plan:
  working_hours: {start: 09:00, end: 17:00}
"""


def rules_path(session: Session) -> Path:
    path = write_files(session) / "profile" / "preferences.yaml"
    path.write_text(RULES, encoding="utf-8")
    return path


def boxes(page: str) -> dict[str, str]:
    """Return what a browser would post for the form as `page` shows it."""
    inside = page.split('action="/profile/rules"', 1)[1].split("</form>", 1)[0]
    found = {}
    for tag in re.findall(r"<input[^>]*>", inside):
        name, value = re.search(r' name="([^"]*)"', tag), re.search(r' value="([^"]*)"', tag)
        assert name and value
        if 'type="checkbox"' not in tag or tag.endswith(" checked>"):
            found[name[1]] = html.unescape(value[1])
    for name_, text in re.findall(
        r'<textarea[^>]* name="(\w+)"[^>]*>(.*?)</textarea>', inside, re.S
    ):
        found[name_] = html.unescape(text)
    chosen = re.search(r'<option value="(\w*)" selected', inside)
    assert chosen
    found["work_authorization"] = chosen[1]
    del found["csrf"]
    return found


def send(client: TestClient, fields: dict[str, str]) -> tuple[int, str]:
    reply = post(client, "/profile/rules", urlencode(fields))
    return reply.status_code, reply.text


def opened(client: TestClient) -> dict[str, str]:
    return boxes(client.get("/profile/rules").text)


def test_saving_changes_only_what_was_edited(session: Session) -> None:
    path = rules_path(session)
    client = web(session)
    page = client.get("/profile/rules").text
    assert check_page(page) == [] and boxes(page)["excluded_companies"] == "Acme, Inc."
    assert send(client, boxes(page))[0] == 303 and path.read_text(encoding="utf-8") == RULES
    fields = boxes(page) | {
        "locations": "Boston, MA\r\nNew York, NY", "min_salary_usd": "$90k",
        "excluded_title_words": "senior, vice president, staff",
        "work_authorization": "us_citizen", "weekly_time_budget_hours": "7.5",
    }  # fmt: skip
    del fields["remote_ok"]  # not ticked
    assert send(client, fields)[0] == 303
    text = path.read_text(encoding="utf-8")
    for kept in ("# my rules", "# home", "the hub", "work_rights: [US]", "start: 09:00"):
        assert kept in text
    after = load_preferences()
    assert after is not None and after.hard_constraints.locations == ["Boston, MA", "New York, NY"]
    assert after.hard_constraints.excluded_title_words == ["senior", "vice president", "staff"]
    assert after.hard_constraints.min_salary_usd == 90_000 and after.weekly_time_budget_hours == 7.5
    assert not after.hard_constraints.remote_ok and after.hard_constraints.hybrid_ok
    assert after.work_authorization == "us_citizen"
    copies = list(path.parent.glob("preferences.yaml.before-*"))
    assert [copy.read_text(encoding="utf-8") for copy in copies] == [RULES]
    assert 'role="status">Saved.' in client.get("/profile?saved=rules").text


def test_setup_needs_no_starter_files(session: Session) -> None:
    client = web(session)
    page = client.get("/profile").text
    assert '<a href="/profile/rules">Set them</a>' in page and check_page(page) == []
    assert send(client, opened(client) | {"locations": "Boston, MA"})[0] == 303
    saved = load_preferences()
    assert saved == Preferences.model_validate({"hard_constraints": {"locations": ["Boston, MA"]}})
    assert "Use the starter criteria" in page
    assert post(client, "/profile/rubric/start", "", token="wrong").status_code == 403
    assert load_rubric() is None
    assert post(client, "/profile/rubric/start", "").status_code == 303
    assert load_rubric() == starter_rubric()
    path = data_dir() / "profile" / "rubric.yaml"
    path.write_text("mine", encoding="utf-8")
    post(client, "/profile/rubric/start", "")  # from a page left open
    assert path.read_text(encoding="utf-8") == "mine"


def test_mistakes_are_explained_and_nothing_is_saved(session: Session) -> None:
    path = rules_path(session)
    client = web(session)
    fields = opened(client) | {
        "min_salary_usd": "a lot", "weekly_time_budget_hours": "0", "locations": "Rome, Italy",
    }  # fmt: skip
    for name in ("remote_ok", "hybrid_ok", "onsite_ok"):
        del fields[name]
    status, page = send(client, fields)
    assert status == 200 and path.read_text(encoding="utf-8") == RULES
    for name in ("min_salary_usd", "weekly_time_budget_hours", "remote_ok"):
        assert f'id="{name}-error"' in page and f'href="#{name}"' in page
    assert boxes(page) == fields and check_page(page) == []
    assert re.findall(r'id="(\w+)"[^>]* autofocus', page) == ["remote_ok"]


def test_a_changed_file_is_not_overwritten(session: Session) -> None:
    path = rules_path(session)
    client = web(session)
    fields = opened(client) | {"min_salary_usd": "80000"}
    path.write_text(RULES.replace("Inc.", "Ltd."), encoding="utf-8")
    status, page = send(client, fields)
    assert status == 200 and "changed after you opened" in page
    assert "80000" not in path.read_text(encoding="utf-8")


def test_new_places_are_warned_about_but_left_out_words_are_not(session: Session) -> None:
    path = rules_path(session)
    scored_already()
    client = web(session)
    assert send(client, opened(client) | {"excluded_title_words": "intern"})[0] == 303
    status, page = send(client, opened(client) | {"locations": "Chicago, IL"})
    assert status == 200 and "can cost money" in page and "Chicago" not in path.read_text()
    assert send(client, boxes(page))[0] == 303 and "Chicago" in path.read_text()


def test_the_forms_alone_make_the_profile_ready(session: Session) -> None:
    client = web(session)
    you = {"name": "Jane Sample", "school_0": "U", "degree_0": "BS CS", "graduation_0": "May 2027"}
    you |= {"skills": "Python", "interests": "robotics", "version": "new"}
    assert post(client, "/profile/you", urlencode(you)).status_code == 303
    assert send(client, opened(client) | {"locations": "Boston, MA"})[0] == 303
    post(client, "/profile/rubric/start", "")
    folder = data_dir() / "inputs" / "resume"
    folder.mkdir(parents=True)
    (folder / "resume.txt").write_text("Built a tool.", encoding="utf-8")
    assert missing_items(session) == []


@pytest.mark.parametrize(
    ("text", "pay"),
    [("90000", 90_000), ("$90,000", 90_000), ("90K", 90_000), ("90000.00", 90_000), ("90", None),
     ("9" * 19, None), ("-90000", None), ("1e5", None), ("90,00", None), ("٩٠٠٠٠", 90_000)],
)  # fmt: skip
def test_pay_is_read_as_people_write_it(text: str, pay: int | None) -> None:
    assert read_pay(text) == pay


@pytest.mark.parametrize("value", ["no", "2027", "{a: [", "# x", "a: b", "😀", "'\"", "\x00 y"])
def test_odd_text_stays_text_and_a_rule_can_be_emptied(value: str) -> None:
    changes, errors = read_changes(RULES, {"excluded_companies": value, "locations": ""})
    text = edited_preferences(RULES, changes)
    assert not errors and "# my rules" in text and "location_aliases" in text
    again, _ = read_changes(text, {"excluded_companies": value, "locations": ""})
    assert again == {}


def test_a_line_left_empty_in_the_file_can_be_filled_in(session: Session) -> None:
    """ "locations:" with nothing after it counts as not set (CH-364)."""
    path = rules_path(session)
    path.write_text("hard_constraints:\n  locations:  # anywhere\n  remote_ok: true\n")
    client = web(session)
    version = re.search(r'name="version" value="([^"]*)"', client.get("/profile/rules").text)
    assert version
    fields = {
        "version": version[1], "locations": "Boston, MA", "modes": "1", "remote_ok": "yes",
        "hybrid_ok": "yes", "onsite_ok": "yes", "weekly_time_budget_hours": "5", "confirmed": "1",
    }  # fmt: skip
    post(client, "/profile/rules", urlencode(fields))
    saved = load_preferences(path)
    assert saved is not None and saved.hard_constraints.locations == ["Boston, MA"]
    assert "# anywhere" in path.read_text(encoding="utf-8")
