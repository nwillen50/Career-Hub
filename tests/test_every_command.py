"""Faults found by using every `hub` command the way its user would. Everyone here is made up."""

from __future__ import annotations

from pathlib import Path

import pytest

from careerhub.cli import main
from careerhub.core.migrate import migrate
from careerhub.core.models import Person
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.storage import open_database, session_factory
from careerhub.modules.jobs import list_sources
from careerhub.modules.jobs.targets import Target, load_targets, save_targets
from careerhub.profile.contact_names import without_contacts
from careerhub.profile.redact import personal_text, transcript_text

MUSE = "https://www.themuse.com"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> InMemoryKeyStore:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    keys = InMemoryKeyStore()
    migrate(open_database(keys))
    return keys


@pytest.mark.parametrize(
    "text",
    [
        "DOB MM/DD/YYYY: 03/12/2001",
        "DOB  (MM/DD/YYYY)  03/12/2001",
        "DOB [MM/DD/YYYY]: 03/12/2001",
        "DOB (day/month/year): 12 03 2001",
        "DOB; 03/12/2001",
        "DOB \u2022 12 March 2001",
        "DOB/Gender: 03/12/2001",
        "DOB and place of birth: 12 March 2001",
        "Birthday (12 March 2001)",
        "Birthday was March 12, 2001",
        "Born Monday, March 12, 2001",
        "born at Example Hospital on March 12, 2001",
        "Born and raised in Boston, March 12, 2001",
    ],
)
def test_a_birth_date_is_removed_however_its_label_is_written(text: str) -> None:
    assert "2001" not in personal_text(text, "Jane Sample")
    assert "2001" not in transcript_text(text, "Jane Sample")


@pytest.mark.parametrize(
    "text", ["Birthday App: React, 12 Jan 2024", "Born This Way Foundation, Intern, June 3, 2024"]
)
def test_other_work_that_sounds_like_a_birth_date_stays(text: str) -> None:
    assert personal_text(text, "Jane Sample") == text


@pytest.mark.parametrize(
    "contact",
    [
        "Ana Example Ph.D.",
        "Dr. Ana Example (She/Her)",
        "Ana M. Example (She/Her)",
        "Ana Example JD",
    ],
)
def test_pronouns_and_dotted_titles_do_not_keep_a_contacts_name(
    store: InMemoryKeyStore, contact: str
) -> None:
    with session_factory(open_database(store))() as session:
        session.add(Person(full_name=contact))
        session.commit()
        assert "Example" not in without_contacts(session, "Did Ana Example leave?")


def test_a_second_muse_search_is_not_dropped_silently(
    store: InMemoryKeyStore, capsys: pytest.CaptureFixture[str]
) -> None:
    first = ["sources", "add", "themuse", "Muse", MUSE, "--category", "Software Engineering"]
    second = ["sources", "add", "themuse", "Muse data", MUSE, "--category", "Data Science"]
    assert main(first, store) == 0
    assert main(first, store) == 0  # the same again changes nothing
    capsys.readouterr()
    assert main(second, store) == 1
    assert "Nothing saved" in capsys.readouterr().out
    second[4] += "/#data"
    assert main(second, store) == 0
    with session_factory(open_database(store))() as session:
        found = [s.config["category"] for s in list_sources(session)]
    assert found == ["Software Engineering", "Data Science"]


def test_a_source_nothing_can_read_is_refused(
    store: InMemoryKeyStore, capsys: pytest.CaptureFixture[str]
) -> None:
    url = "https://boards.greenhouse.io/acme"
    assert main(["sources", "add", "greenhuose", "Acme", url], store) == 2
    assert "Choose one of: greenhouse" in capsys.readouterr().out
    with session_factory(open_database(store))() as session:
        assert list_sources(session) == []


def test_a_school_after_the_words_is_a_school(store: InMemoryKeyStore) -> None:
    sessions = session_factory(open_database(store))
    with sessions() as session:
        session.add(Person(full_name="Ana Example", how_known="former manager"))
        session.commit()
    assert main(["people", "tag", "1", "--school"], store) == 2
    with sessions() as session:
        assert session.get_one(Person, 1).how_known == "former manager"
    words = ["people", "tag", "1", "met", "at", "a", "talk", "--school", "Example University"]
    assert main(words, store) == 0
    with sessions() as session:
        person = session.get_one(Person, 1)
        assert (person.how_known, person.schools) == ("met at a talk", ["Example University"])


def test_disabling_a_company_listed_twice_disables_both(store: InMemoryKeyStore) -> None:
    boards = (("greenhouse", "acme"), ("lever", "acme-labs"))
    save_targets([Target(name="Acme", board_kind=k, board=b, enabled=True) for k, b in boards])  # type: ignore[arg-type]
    assert main(["targets", "disable", "Acme"], store) == 0
    assert [t.enabled for t in load_targets()] == [False, False]


def test_ctrl_c_at_a_question_stops_without_a_traceback(
    store: InMemoryKeyStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def interrupt(_question: str) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupt)
    assert main(["jobs", "close", "1"], store) == 130
    assert "Stopped." in capsys.readouterr().out
