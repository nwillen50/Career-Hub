"""Editing `profile.md` from the Profile tab (CH-298)."""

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
from test_profile_tab import web, write_files
from test_reactions import post

from careerhub.core.settings import load_settings
from careerhub.modules.jobs.scoring import profile_snapshot
from careerhub.profile.changes import check
from careerhub.profile.files import load_preferences, load_profile_doc
from careerhub.profile.rubric import load_rubric
from careerhub.web.profile_form import split_items

session = test_profile_tab.session  # the fixture
PROFILE = """---
# my notes
name: Jane Sample
aliases: [jsample]   # my username
education:
  - {school: Example University, degree: BS Physics, graduation: 2027-05-15}  # on time
skills:
  - Python  # daily
  - Java (Spring, Hibernate)
interests: [robotics]
---

I like building things.

--- and dashes
"""


def profile_path(session: Session) -> Path:
    path = write_files(session) / "profile" / "profile.md"
    path.write_text(PROFILE, encoding="utf-8")
    return path


def boxes(page: str) -> dict[str, str]:
    """Return what a browser would post for the form as `page` shows it."""
    inside = page.split('action="/profile/you"', 1)[1].split("</form>", 1)[0]
    found = {}
    for tag in re.findall(r"<input[^>]*>", inside):
        name, value = re.search(r' name="([^"]*)"', tag), re.search(r' value="([^"]*)"', tag)
        assert name and value
        found[name[1]] = html.unescape(value[1])
    for name_, text in re.findall(
        r'<textarea[^>]* name="(\w+)"[^>]*>(.*?)</textarea>', inside, re.S
    ):
        found[name_] = (
            html.unescape(text).replace("\r", "").replace("\n", "\r\n")
        )  # as browsers send it
    del found["csrf"]
    return found


def opened(client: TestClient) -> dict[str, str]:
    return boxes(client.get("/profile/you").text)


def send(client: TestClient, fields: dict[str, str]) -> tuple[int, str]:
    reply = post(client, "/profile/you", urlencode(fields))
    return reply.status_code, reply.text


def copies(path: Path) -> list[Path]:
    return sorted(path.parent.glob("profile.md.before-*"))


def scored_already() -> None:
    """Record the profile as it is now as the one the last nightly run scored with."""
    doc = load_profile_doc()
    assert doc is not None
    settings = load_settings()
    check(
        profile_snapshot(doc, None, load_preferences(), load_rubric()),
        settings.score_typo_distance,
        settings.score_free_text_change_percent,
    )


def test_saving_changes_one_field_and_keeps_comments_notes_and_a_copy(session: Session) -> None:
    path = profile_path(session)
    client = web(session)
    page = client.get("/profile/you").text
    assert check_page(page) == [] and "<h1>Edit about you</h1>" in page
    status, _ = send(
        client, {**boxes(page), "skills": "Python\r\nJava (Spring, Hibernate)\r\nSQL, Go"}
    )
    assert status == 303
    text = path.read_text(encoding="utf-8")
    assert text == PROFILE.replace("Hibernate)\n", "Hibernate)\n  - SQL\n  - Go\n")
    assert [copy.read_text(encoding="utf-8") for copy in copies(path)] == [PROFILE]
    assert path.stat().st_mode & 0o777 == copies(path)[0].stat().st_mode & 0o777 == 0o600
    assert "Saved." in client.get("/profile?saved=you").text


def test_saving_without_a_change_leaves_the_file_exactly_as_it_was(session: Session) -> None:
    path = profile_path(session)
    client = web(session)
    assert send(client, opened(client))[0] == 303
    assert path.read_text(encoding="utf-8") == PROFILE and copies(path) == []


def test_with_no_file_the_form_creates_it(session: Session, tmp_path: Path) -> None:
    client = web(session)
    assert '<a href="/profile/you">Fill it in</a>' in client.get("/profile").text
    fields = opened(client) | {
        "name": "Jane: Sample", "school_0": "Example University", "degree_0": "BS Physics",
        "graduation_0": "May 2027", "skills": "C++, C#, no", "about": "I like\r\n---\r\nrobots",
    }  # fmt: skip
    assert send(client, fields)[0] == 303
    doc = load_profile_doc()
    assert doc is not None and doc.name == "Jane: Sample" and doc.skills == ["C++", "C#", "no"]
    assert str(doc.education[0].graduation) == "2027-05-01" and doc.about == "I like\n---\nrobots"
    assert copies(tmp_path / "data" / "profile" / "profile.md") == []


def test_mistakes_are_explained_beside_their_field_and_the_typing_stays(session: Session) -> None:
    path = profile_path(session)
    client = web(session)
    fields = opened(client) | {
        "name": " ", "graduation_0": "2027-06-31", "degree_1": "MS <b>", "about": "new words",
    }  # fmt: skip
    status, page = send(client, fields)
    assert status == 200 and path.read_text(encoding="utf-8") == PROFILE
    for name in ("name", "graduation_0", "school_1"):
        assert f'id="{name}-error"' in page and f'href="#{name}"' in page
        assert re.search(rf'id="{name}"[^>]*aria-describedby="{name}-error[^>]*aria-invalid', page)
    assert boxes(page) == fields and "<b>" not in page
    assert check_page(page) == [] and page.count(" autofocus") == 1
    late = send(client, opened(client) | {"skills": "x" * 201, "graduation_0": "soon"})[1]
    assert re.search(r'id="graduation_0"[^>]* autofocus', late)  # the first one on the page


def test_a_file_changed_since_the_page_was_opened_is_not_overwritten(session: Session) -> None:
    path = profile_path(session)
    client = web(session)
    fields = opened(client) | {"interests": "chess"}
    path.write_text(PROFILE.replace("robotics", "biology"), encoding="utf-8")
    status, page = send(client, fields)
    assert status == 200 and "changed after you opened" in page and check_page(page) == []
    assert boxes(page)["interests"] == "chess"  # what was typed stays
    assert "biology" in path.read_text(encoding="utf-8") and copies(path) == []
    assert "changed after you opened" in send(client, boxes(page))[1]


def test_a_double_click_on_save_ends_on_saved(session: Session) -> None:
    path = profile_path(session)
    client = web(session)
    fields = opened(client) | {"graduation_0": "Dec 2027"}
    assert [send(client, fields)[0] for _ in range(2)] == [303, 303]
    assert "graduation: 2027-12-01}  # on time" in path.read_text(encoding="utf-8")
    assert len(copies(path)) == 1


def test_a_file_with_a_typo_is_reported_and_never_rewritten(session: Session) -> None:
    path = profile_path(session)
    client = web(session)
    fields = opened(client)
    broken = PROFILE.replace("skills:", "skils:")
    path.write_text(broken, encoding="utf-8")
    assert client.get("/profile/you").status_code == 503
    status, page = send(client, fields)
    assert status == 200 and "Nothing was saved." in page and "skils" in page
    assert path.read_text(encoding="utf-8") == broken and copies(path) == []


def test_a_change_that_scores_jobs_again_is_said_before_it_is_saved(session: Session) -> None:
    path = profile_path(session)
    scored_already()
    client = web(session)
    status, page = send(client, opened(client) | {"interests": "robotics, health"})
    assert status == 200 and "can cost money" in page and "interests: 1 added" in page
    assert path.read_text(encoding="utf-8") == PROFILE and check_page(page) == []
    assert send(client, boxes(page))[0] == 303
    assert "health" in path.read_text(encoding="utf-8")
    # That run is coming anyway now, so the next change isn't asked about.
    assert send(client, opened(client) | {"interests": "health"})[0] == 303


def test_a_typo_fix_is_saved_without_asking(session: Session) -> None:
    profile_path(session)
    scored_already()
    client = web(session)
    assert send(client, opened(client) | {"interests": "robotic"})[0] == 303


def test_emptying_a_school_takes_it_out(session: Session) -> None:
    profile_path(session)
    client = web(session)
    fields = opened(client) | {"school_0": "", "degree_0": "", "graduation_0": ""}
    assert send(client, fields | {"school_1": "Other U", "degree_1": "MS CS"})[0] == 303
    doc = load_profile_doc()
    assert doc is not None
    assert [(e.school, e.degree, e.graduation) for e in doc.education] == [
        ("Other U", "MS CS", None)
    ]


@pytest.mark.parametrize(
    "value",
    ["a" * 5000, "\x00\x1b[31m\u2028x", "{a: [", "- - -", "#x", "'\"", "null", "2027", "😀 é"],
)
def test_odd_text_is_kept_as_text_or_refused(session: Session, value: str) -> None:
    path = profile_path(session)
    client = web(session)
    fields = opened(client) | {"name": value, "skills": value, "interests": value, "about": value}
    status, page = send(client, fields)
    doc = load_profile_doc()
    assert doc is not None
    if len(value) > 200:
        assert status == 200 and "over 200 characters" in page
        assert path.read_text(encoding="utf-8") == PROFILE
    else:
        assert status == 303 and doc.skills == [doc.name] == doc.interests
        assert "# my notes" in path.read_text(encoding="utf-8")


def test_a_full_disk_keeps_the_old_file(session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    path = profile_path(session)
    client = web(session)

    def full(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("careerhub.profile.edit.write_private", full)
    status, page = send(client, opened(client) | {"name": "Jo"})
    assert status == 200 and "nothing was changed" in page and boxes(page)["name"] == "Jo"
    assert path.read_text(encoding="utf-8") == PROFILE


def test_saving_needs_the_token(session: Session) -> None:
    path = profile_path(session)
    client = web(session)
    body = urlencode(opened(client) | {"name": "Eve"})
    assert post(client, "/profile/you", body, token="wrong").status_code == 403
    assert path.read_text(encoding="utf-8") == PROFILE


def test_a_long_item_already_in_the_file_does_not_block_a_new_one(session: Session) -> None:
    path = profile_path(session)
    long = ("built robots " * 20).strip()
    path.write_text(PROFILE.replace("- Python  # daily", f"- {long}"), encoding="utf-8")
    client = web(session)
    fields = opened(client)
    assert send(client, fields | {"skills": fields["skills"] + "\r\nGo"})[0] == 303


def test_commas_inside_brackets_do_not_split() -> None:
    nested = "AWS (S3, EC2 (spot), Lambda)"
    assert split_items(f"{nested}, SQL", []) == [nested, "SQL"]
    assert split_items("1) robots, 2) AI", []) == ["1) robots", "2) AI"]


def test_a_broken_rules_file_does_not_hide_the_warning(session: Session) -> None:
    path = profile_path(session)
    scored_already()
    path.with_name("preferences.yaml").write_text("typo: 1\n", encoding="utf-8")
    client = web(session)
    status, page = send(client, opened(client) | {"interests": "health"})
    assert status == 200 and "can cost money" in page and "preferences (" not in page
    assert send(client, opened(client) | {"name": "Jo Sample"})[0] == 303  # nothing to warn about
