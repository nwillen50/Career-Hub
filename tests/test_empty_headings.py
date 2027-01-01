"""A heading with nothing under it can be filled in from the app (CH-364). Made-up data.

It counts as "not set" when a file is read, so the three places that edit the files must take it
for an empty one too.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from careerhub.modules.proposals import PreferenceChange, apply_change
from careerhub.profile.edit import edited_preferences, edited_profile
from careerhub.profile.files import parse_profile_doc, parse_yaml
from careerhub.web import profile_form, rules_form

#: The example file with every rule turned off by a `#`, as its first line invites.
NO_RULES = """# my rules
hard_constraints:
  # locations: ["Boston, MA"]
  # min_salary_usd: 90000
weekly_time_budget_hours: 5
"""
NO_SCHOOL = "---\nname: Jane Sample\neducation:\n  # to add\nskills: [Python]\n---\n"


def test_rules_can_be_saved_when_every_rule_in_the_file_was_commented_out() -> None:
    changes, errors = rules_form.read_changes(NO_RULES, {"min_salary_usd": "90000"})
    assert not errors
    after = rules_form.parse_preferences(edited_preferences(NO_RULES, changes))
    assert after.hard_constraints.min_salary_usd == 90_000
    assert after.weekly_time_budget_hours == 5


def test_a_school_can_be_added_when_education_is_empty_in_the_file() -> None:
    typed = {"school_0": "Tufts", "degree_0": "BS Physics", "graduation_0": "2027-05-15"}
    changes, errors = profile_form.read_changes(NO_SCHOOL, typed)
    assert not errors
    (school,) = parse_profile_doc(edited_profile(NO_SCHOOL, changes)).education
    assert (school.school, school.graduation) == ("Tufts", date(2027, 5, 15))


def test_a_suggested_rule_can_be_made_when_every_rule_was_commented_out() -> None:
    change = PreferenceChange(key="excluded_title_words", action="add", value="sales")
    new = apply_change(parse_yaml(NO_RULES, "preferences.yaml"), change)
    assert new["hard_constraints"]["excluded_title_words"] == ["sales"]


def test_the_rules_page_answers_instead_of_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same through the web app: pressing Save must not end in "Internal Server Error"."""
    import re

    from fastapi.testclient import TestClient

    from careerhub.core.migrate import migrate
    from careerhub.core.secrets import new_database_key
    from careerhub.core.storage import open_engine, session_factory
    from careerhub.web.app import create_app

    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile" / "preferences.yaml").write_text(NO_RULES)
    engine = open_engine(tmp_path / "t.db", new_database_key(), one_connection_per_use=True)
    migrate(engine)
    app = create_app("tok", 8765, lambda: True, session_factory(engine))
    here = "http://127.0.0.1:8765"
    client = TestClient(app, base_url=here, raise_server_exceptions=False)
    client.get("/?t=tok")
    page = client.get("/profile/rules").text
    hidden = {
        name: re.findall(rf'name="{name}" value="([^"]*)"', page)[0] for name in ("csrf", "version")
    }
    reply = client.post(
        "/profile/rules",
        data={**hidden, "min_salary_usd": "90000"},
        headers={"origin": here},
        follow_redirects=False,
    )
    assert reply.status_code == 303
    assert "min_salary_usd: 90000" in (tmp_path / "profile" / "preferences.yaml").read_text()
