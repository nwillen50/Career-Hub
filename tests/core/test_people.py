"""One person is saved once, and two people with one name stay two (CH-271). Names are made up."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Person
from careerhub.core.people import different_profiles, name_key, profile_key
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.network import import_alumni
from careerhub.profile.linkedin import ImportReport, import_connections

ADA = "https://www.linkedin.com/in/ada-sample"


@pytest.fixture
def session(tmp_path: Path) -> Session:
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def linkedin(session: Session, folder: Path, *rows: str) -> ImportReport:
    path = folder / "Connections.csv"
    head = "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
    path.write_text(head + "".join(f"{row}\n" for row in rows), encoding="utf-8")
    return import_connections(session, path)


def alumni(session: Session, folder: Path, *rows: str) -> tuple[int, int, int]:
    """Import "name,company,link" rows; return (created, tagged, unchanged)."""
    path = folder / "alumni.csv"
    path.write_text("Name,Company,LinkedIn\n" + "".join(f"{r}\n" for r in rows), encoding="utf-8")
    report = import_alumni(session, path, "Example University")
    return report.created, report.tagged, report.unchanged


def people(session: Session) -> list[tuple[str, str, bool]]:
    """Return (name, company, is an alum) for everyone saved."""
    rows = session.scalars(select(Person).order_by(Person.id))
    return [
        (p.full_name, p.company.name if p.company else "", "alumni:" in (p.how_known or ""))
        for p in rows
    ]


@pytest.mark.parametrize(
    "link",
    [
        "linkedin.com/in/ada-sample/",
        "http://uk.linkedin.com/in/Ada-Sample?trk=x",
        "www.linkedin.com/in/ada-sample#top",
        "https://www.linkedin.com/in/ada-sample/details/experience",
    ],
)
def test_spellings_of_one_profile_link_are_the_same(link: str) -> None:
    assert profile_key(link) == profile_key(ADA) and not different_profiles(link, ADA)


def test_only_two_linkedin_profiles_can_differ() -> None:
    assert different_profiles(ADA, "linkedin.com/in/other")
    assert not different_profiles(ADA, "https://ada.example")
    assert not different_profiles(ADA, "https://www.linkedin.com/in/ACoAAB12345")
    assert not different_profiles(ADA, None) and not different_profiles("", "")
    assert profile_key(None) == "" and profile_key("https://x.example/a/") == "x.example/a"
    assert profile_key("linkedin.com/in/jos%C3%A9") == profile_key("linkedin.com/in/jose\u0301")
    assert name_key(" Jose\u0301  SAMPLE ") == name_key("José Sample")


@pytest.mark.parametrize("link", ["linkedin.com/in/ada-sample/", ""])
def test_an_alum_later_found_on_linkedin_is_one_person(
    session: Session, tmp_path: Path, link: str
) -> None:
    alumni(session, tmp_path, f"ada sample,Acme,{link}")
    assert linkedin(session, tmp_path, f"Ada,Sample,{ADA},,Acme,Engineer,").created == 0
    assert people(session) == [("ada sample", "Acme", True)]
    assert linkedin(session, tmp_path, f"Ada,Sample,{ADA},,Acme,Engineer,").unchanged == 1


def test_two_people_with_one_name_at_one_company_stay_two(session: Session, tmp_path: Path) -> None:
    linkedin(session, tmp_path, "John,Smith,https://www.linkedin.com/in/john-a,,Acme,Eng,")
    row = "John Smith,Acme,https://www.linkedin.com/in/john-b"
    assert alumni(session, tmp_path, row) == (1, 0, 0)
    assert people(session) == [("John Smith", "Acme", False), ("John Smith", "Acme", True)]
    assert alumni(session, tmp_path, row) == (0, 0, 1)


def test_importing_a_list_again_after_a_job_change_adds_nobody(
    session: Session, tmp_path: Path
) -> None:
    linkedin(session, tmp_path, f"Ada,Sample,{ADA},,Acme,Eng,")
    assert alumni(session, tmp_path, "Ada Sample,Acme,") == (0, 1, 0)
    linkedin(session, tmp_path, f"Ada,Sample,{ADA},,Globex,Eng,")
    assert alumni(session, tmp_path, "Ada Sample,Acme,") == (0, 0, 1)
    assert people(session) == [("Ada Sample", "Globex", True)]


def test_a_second_person_with_the_name_in_the_same_list_is_still_added(
    session: Session, tmp_path: Path
) -> None:
    assert alumni(session, tmp_path, "John Smith,Acme,") == (1, 0, 0)
    both = ("John Smith,Acme,", "John Smith,Globex,")
    assert alumni(session, tmp_path, *both) == (1, 0, 1)
    assert alumni(session, tmp_path, *reversed(both)) == (0, 0, 2)
    assert [company for _, company, _ in people(session)] == ["Acme", "Globex"]


def test_large_imports_stay_quick(session: Session, tmp_path: Path) -> None:
    import time

    rows = [f"Person{i},Sample,https://www.linkedin.com/in/p{i},,Acme,Eng," for i in range(1500)]
    started = time.perf_counter()
    assert linkedin(session, tmp_path, *rows).created == 1500
    assert linkedin(session, tmp_path, *rows).unchanged == 1500
    assert time.perf_counter() - started < 20


@pytest.mark.parametrize(
    "site", ["https://alumni.example.edu/profile", "https://www.linkedin.com/profile/view"]
)
def test_links_that_name_the_person_after_the_question_mark_differ(
    session: Session, tmp_path: Path, site: str
) -> None:
    rows = (f"John Smith,Acme,{site}?id=1", f"John Smith,Globex,{site}?id=2")
    assert alumni(session, tmp_path, *rows) == (2, 0, 0)


def test_a_namesake_in_another_list_of_the_same_school_is_saved(
    session: Session, tmp_path: Path
) -> None:
    """One file per class year is common; the second John Smith must not vanish."""
    assert alumni(session, tmp_path, "John Smith,Acme,") == (1, 0, 0)
    assert alumni(session, tmp_path, "John Smith,Globex,") == (1, 0, 0)


def test_two_moves_are_both_remembered_once(session: Session, tmp_path: Path) -> None:
    for company in ("Acme", "Globex", "Acme", "Initech", ""):
        linkedin(session, tmp_path, f"Ada,Sample,{ADA},,{company},Eng,")
    person = session.scalars(select(Person)).one()
    assert person.notes == "Formerly at Acme\nFormerly at Globex\nFormerly at Initech"
    for company in ("Acme", "Initech"):
        assert alumni(session, tmp_path, f"Ada Sample,{company},")[0] == 0
