"""People and companies as they are written in lists people make (CH-369). Made-up data."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.companies import (
    decide_merge,
    get_or_create_company,
    pending_merges,
    split_company,
    suggest_merges,
)
from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Person
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.network import warm_paths
from careerhub.modules.network.alumni import import_alumni
from careerhub.profile.files import ProfileFileError
from careerhub.profile.linkedin import import_connections

HEADER = "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
LINK = "https://www.linkedin.com/in/"


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def linkedin(session: Session, tmp_path: Path, *rows: str) -> None:
    path = tmp_path / "Connections.csv"
    path.write_text(HEADER + "\n".join(rows) + "\n", encoding="utf-8")
    import_connections(session, path)


def alumni(session: Session, tmp_path: Path, text: str, group: str = "Tufts") -> None:
    path = tmp_path / "alumni.csv"
    path.write_text(text, encoding="utf-8")
    import_alumni(session, path, group)


def everyone(session: Session) -> list[Person]:
    return list(session.scalars(select(Person).order_by(Person.id)))


def test_a_pasted_list_with_a_space_after_each_comma_is_read_as_written(
    session: Session, tmp_path: Path
) -> None:
    alumni(
        session,
        tmp_path,
        "Class, Name, Company, Job Title, Email\n"
        '2019, "Lee, Ana", "Globex, Inc.", Analyst, ana@example.org\n'
        "2020, Bo Li, Initech, Engineer, bo@example.org\n",
    )
    saved = [(p.full_name, p.company.name, p.title, p.email) for p in everyone(session)]
    assert saved == [
        ("Ana Lee", "Globex, Inc.", "Analyst", "ana@example.org"),
        ("Bo Li", "Initech", "Engineer", "bo@example.org"),
    ]


def test_a_connection_listed_under_their_full_first_name_is_one_person(
    session: Session, tmp_path: Path
) -> None:
    """The same profile link, "Mike" on LinkedIn and "Michael" in the school's list."""
    linkedin(session, tmp_path, f"Mike,Chen,{LINK}mike-chen-12,,Globex,Analyst,1 Jan 2026")
    alumni(
        session,
        tmp_path,
        "Name,Company,LinkedIn\nMichael Chen,Globex,linkedin.com/in/mike-chen-12\n",
    )
    (person,) = everyone(session)
    assert person.how_known == "alumni: Tufts"


def test_a_list_without_accents_finds_the_connection(session: Session, tmp_path: Path) -> None:
    linkedin(session, tmp_path, f"José,García,{LINK}jgarcia,,Globex,Analyst,1 Jan 2026")
    alumni(session, tmp_path, "Name,Company\nJose Garcia,Globex\n")
    assert len(everyone(session)) == 1


def test_accepting_both_suggestions_leaves_one_company(session: Session) -> None:
    for name in ("Amazon", "Amazon Web Services", "Amazon Web Services (AWS)"):
        get_or_create_company(session, name)
    session.commit()
    suggest_merges(session)
    said = [decide_merge(session, p.id, accept=True) for p in pending_merges(session)]
    suggest_merges(session)
    said += [decide_merge(session, p.id, accept=True) for p in pending_merges(session)]
    assert [c.name for c in session.scalars(select(Company))] == ["Amazon"], said


def test_two_stealth_startups_are_not_one_employer(session: Session, tmp_path: Path) -> None:
    linkedin(session, tmp_path, f"Ana,Lee,{LINK}ana-lee,,Stealth Startup,Founder,1 Jan 2026")
    posting = get_or_create_company(session, "Stealth Startup")  # of a job added by hand
    assert posting is not None
    assert warm_paths(session, posting.id) == []


def test_a_copied_link_does_not_join_two_people(session: Session, tmp_path: Path) -> None:
    linkedin(session, tmp_path, f"Mike,Chen,{LINK}mike-chen-12,,Globex,Analyst,1 Jan 2026")
    rows = "Name,Company,LinkedIn\nAda Sample,Globex,linkedin.com/in/mike-chen-12\n"
    alumni(session, tmp_path, rows)
    assert len(everyone(session)) == 2


def test_two_people_the_user_split_apart_stay_apart(session: Session) -> None:
    """A yes to one suggestion never undoes a split made by hand."""
    for name in ("Amazon", "Amazon Web Services", "Amazon Web Services (AWS)"):
        get_or_create_company(session, name)
    session.commit()
    suggest_merges(session)
    first, second = pending_merges(session)
    decide_merge(session, first.id, accept=True)
    decide_merge(session, second.id, accept=True)
    (amazon,) = session.scalars(select(Company))
    split_company(session, amazon, "Amazon Web Services (AWS)")
    suggest_merges(session)
    for proposal in pending_merges(session):
        decide_merge(session, proposal.id, accept=True)
    assert len(list(session.scalars(select(Company)))) == 2


def test_a_space_before_an_open_quote_is_still_reported(session: Session, tmp_path: Path) -> None:
    rows = 'Name, Company\n"Lee, Ana, Globex\nBo Li, Initech\nCy Moe, Initech\n'
    with pytest.raises(ProfileFileError, match="never closes"):
        alumni(session, tmp_path, rows)
