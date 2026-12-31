"""Facts from your resume, and people whose name or link changed (CH-355). Made-up data."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Person, ProfileExtraction
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.scoring import preferences_text, profile_text
from careerhub.modules.network.alumni import import_alumni
from careerhub.modules.network.interactions import set_own_words
from careerhub.modules.network.paths import warm_paths
from careerhub.modules.network.people import find_people
from careerhub.profile.contact_names import without_contacts
from careerhub.profile.eligibility import eligibility_from, same_school
from careerhub.profile.extract import ProfileFacts
from careerhub.profile.facts import accepted_facts, decide, education_in, facts_text
from careerhub.profile.linkedin import import_connections
from careerhub.profile.models import Education, ProfileDoc
from careerhub.web.profile_view import gather_profile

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


def read_from_resume(
    session: Session, education: list[dict[str, Any]], accept: bool = True
) -> None:
    row = ProfileExtraction(
        kind="resume",
        file_sha256="a" * 64,
        prompt_version=2,
        status="pending",
        facts={"education": education},
    )
    session.add(row)
    session.commit()
    if accept:
        decide(session, row.id, accept=True)


def write_profile(tmp_path: Path, education: str) -> None:
    folder = tmp_path / "data" / "profile"
    folder.mkdir(parents=True)
    (folder / "profile.md").write_text(
        f"---\nname: Jane Sample\neducation: [{education}]\nskills: [Python]\n---\n"
    )


def test_a_connection_who_changed_their_link_stays_one_person(
    session: Session, tmp_path: Path
) -> None:
    """The export holds every connection once: the old link is gone from it, so it is one person."""
    linkedin(session, tmp_path, f"Ada,Sample,{LINK}ada-sample-8b1234,,Acme,Engineer,05 Oct 2024")
    ada = session.scalars(select(Person)).one()
    set_own_words(session, ada.id, "lab partner")
    linkedin(session, tmp_path, f"Ada,Sample,{LINK}adasample,,Acme,Engineer,05 Oct 2024")
    # later she moves: only the copy without the user's words follows her
    linkedin(session, tmp_path, f"Ada,Sample,{LINK}adasample,,Globex,Engineer,05 Oct 2024")
    everyone = [
        (p.full_name, p.company.name if p.company else None, p.how_known)
        for p in session.scalars(select(Person))
    ]
    assert everyone == [("Ada Sample", "Globex", "lab partner")]
    assert ada.company_id is not None
    assert warm_paths(session, ada.company_id, schools=[])


def test_a_connection_who_changed_their_name_is_found_under_it(
    session: Session, tmp_path: Path
) -> None:
    linkedin(session, tmp_path, f"Ada,Sample,{LINK}ada,,Acme,Engineer,05 Oct 2024")
    linkedin(session, tmp_path, f"Ada,Lindqvist,{LINK}ada,,Acme,Engineer,05 Oct 2024")
    assert [p.full_name for p in find_people(session, "Lindqvist")] == ["Ada Lindqvist"]


def test_the_review_shows_the_graduation_date_it_asks_you_to_accept(
    session: Session, tmp_path: Path
) -> None:
    """A misread date is invisible, and once accepted it hides new-grad jobs."""
    write_profile(tmp_path, "{school: Tufts University, degree: BS Physics}")
    read_from_resume(
        session,
        [{"school": "Tufts University", "degree": "BS Physics", "graduation": "May 2024"}],
        accept=False,
    )
    (item,) = gather_profile(session).pending
    decide(session, item.id, accept=True)
    doc = ProfileDoc(
        name="Jane Sample", education=[Education(school="Tufts University", degree="BS Physics")]
    )
    used = eligibility_from(doc, None, education_in(accepted_facts(session)))
    assert used.graduation == date(2024, 5, 1)  # what the filters now go by
    assert "2024" in " ".join(item.lines), f"the page showed only {item.lines}"


def test_the_scorer_is_told_the_graduation_date_accepted_from_the_resume(session: Session) -> None:
    doc = ProfileDoc(name="Jane Sample", interests=["optics"])
    read_from_resume(
        session,
        [{"school": "Tufts University", "degree": "BS Physics", "graduation": "May 2027"}],
    )
    told = profile_text(doc, accepted_facts(session)) + preferences_text(doc, None)
    assert "BS Physics" in told
    assert "2027" in told, told


def test_a_second_degree_at_a_school_you_typed_reaches_the_scorer(session: Session) -> None:
    doc = ProfileDoc(
        name="Jane Sample",
        education=[
            Education(school="Tufts University", degree="BS Physics", graduation=date(2025, 5, 1))
        ],
    )
    read_from_resume(
        session,
        [
            {
                "school": "Tufts University",
                "degree": "MS Computer Science",
                "graduation": "May 2027",
            },
            {"school": "Tufts University", "degree": "BS Physics", "graduation": "May 2025"},
        ],
    )
    facts = accepted_facts(session)
    assert eligibility_from(doc, None, education_in(facts)).highest_degree == "master"
    told = profile_text(doc, facts) + preferences_text(doc, None)
    assert "MS Computer Science" in told, told


def test_the_degree_you_typed_wins_when_the_school_is_written_shorter(session: Session) -> None:
    doc = ProfileDoc(name="Jane Sample", education=[Education(school="Tufts", degree="BA Physics")])
    read_from_resume(session, [{"school": "Tufts University", "degree": "BS Biology"}])
    told = profile_text(doc, accepted_facts(session))
    assert "BS Biology" not in told, told


def test_the_latest_of_two_bachelors_gives_the_graduation_date(session: Session) -> None:
    """A transfer student whose resume lists the first college first."""
    rows = [
        {"school": "Example State", "degree": "BS Biology", "graduation": "May 2024"},
        {"school": "Tufts University", "degree": "BS Physics", "graduation": "May 2027"},
    ]
    read_from_resume(session, rows)
    facts = education_in(accepted_facts(session))
    typed = ProfileDoc(
        name="J",
        education=[
            Education(school="Example State", degree="BS Biology", graduation=date(2024, 5, 1)),
            Education(school="Tufts University", degree="BS Physics", graduation=date(2027, 5, 1)),
        ],
    )
    assert eligibility_from(typed, None).graduation == date(2027, 5, 1)
    assert eligibility_from(ProfileDoc(name="J"), None, facts).graduation == date(2027, 5, 1)


def test_the_group_you_name_is_the_group_people_get(session: Session, tmp_path: Path) -> None:
    """A career office's "Program" column is the degree program, not a club."""
    path = tmp_path / "grads.csv"
    path.write_text("Name,Program,Class Year,Employer\nBen Example,Computer Science,2019,Acme\n")
    import_alumni(session, path, group="Tufts University")
    assert session.scalars(select(Person)).one().how_known == "alumni: Tufts University"


def test_two_people_with_one_name_stay_two_while_both_are_connections(
    session: Session, tmp_path: Path
) -> None:
    first = f"Ada,Sample,{LINK}ada-one,,Acme,Engineer,05 Oct 2024"
    linkedin(session, tmp_path, first)
    linkedin(session, tmp_path, first, f"Ada,Sample,{LINK}ada-two,,Acme,Analyst,06 Oct 2024")
    assert len(session.scalars(select(Person)).all()) == 2


def test_two_schools_with_nearly_one_name_stay_two() -> None:
    assert same_school("Tufts", "Tufts University") and same_school(
        "tufts  university", "Tufts University"
    )
    for one, other in (
        ("Boston College", "Boston University"),
        ("University of Washington", "Washington University"),
        ("Boston", "Boston Architectural College"),
        ("", "University"),
    ):
        assert not same_school(one, other), (one, other)


def test_a_group_column_still_wins_over_the_group_you_name(
    session: Session, tmp_path: Path
) -> None:
    path = tmp_path / "clubs.csv"
    path.write_text("Name,Club,Employer\nBen Example,Robotics Club,Acme\n")
    import_alumni(session, path, group="Tufts University")
    assert session.scalars(select(Person)).one().how_known == "alumni: Robotics Club"


# --- What the second review found in the first version ---
def test_two_rows_of_one_file_stay_two_people(session: Session, tmp_path: Path) -> None:
    """The saved one's row has no link this time; a new namesake at the same employer has one."""
    linkedin(session, tmp_path, f"Jin,Lee,{LINK}jin-a,,Acme,Engineer,05 Oct 2024")
    linkedin(
        session,
        tmp_path,
        "Jin,Lee,,,Acme,Engineer,05 Oct 2024",
        f"Jin,Lee,{LINK}jin-b,,Acme,Recruiter,01 Dec 2026",
    )
    assert len(session.scalars(select(Person)).all()) == 2


def test_a_namesake_without_an_employer_is_not_the_one_who_left(
    session: Session, tmp_path: Path
) -> None:
    """With no company to go by, a name alone now joins two different profiles."""
    linkedin(session, tmp_path, f"Jin,Lee,{LINK}jin-a,jin.a@example.com,,,05 Oct 2024")
    linkedin(session, tmp_path, f"Jin,Lee,{LINK}jin-b,jin.b@example.com,,,01 Dec 2026")
    people = session.scalars(select(Person)).all()
    assert [(p.profile_url, p.email) for p in people] == [
        (f"{LINK}jin-a", "jin.a@example.com"),
        (f"{LINK}jin-b", "jin.b@example.com"),
    ]


def test_an_alumni_list_with_the_old_name_still_finds_a_renamed_person(
    session: Session, tmp_path: Path
) -> None:
    alumni = tmp_path / "alumni.csv"
    alumni.write_text("Name,Company,Group\nAda Maiden,Acme,Chess Club\n", encoding="utf-8")
    linkedin(session, tmp_path, f"Ada,Maiden,{LINK}ada,,Acme,Engineer,05 Oct 2024")
    import_alumni(session, alumni)
    linkedin(session, tmp_path, f"Ada,Married,{LINK}ada,,Acme,Engineer,05 Oct 2024")
    import_alumni(session, alumni)  # the same list again
    assert len(session.scalars(select(Person)).all()) == 1


def test_links_that_name_nobody_do_not_rename_a_person(session: Session, tmp_path: Path) -> None:
    linkedin(session, tmp_path, f"Ada,Sample,{LINK},,Acme,Engineer,05 Oct 2024")
    linkedin(
        session,
        tmp_path,
        f"Ada,Sample,{LINK},,Acme,Engineer,05 Oct 2024",
        f"Bo,Other,{LINK},,Globex,Chef,05 Oct 2024",
    )
    assert "Ada Sample" in [p.full_name for p in session.scalars(select(Person))]


def test_a_masters_counts_in_the_prompt_beside_a_certificate_at_that_school() -> None:
    doc = ProfileDoc(
        name="Jane Sample",
        education=[
            Education(school="Tufts University", degree="BS CS"),
            Education(school="Tufts University", degree="Certificate in Ethics"),
        ],
    )
    facts = ProfileFacts.model_validate(
        {"education": [{"school": "Tufts University", "degree": "MS Physics"}]}
    )
    assert "MS Physics" in facts_text(facts, doc)


def test_the_old_name_of_a_renamed_contact_is_still_removed(
    session: Session, tmp_path: Path
) -> None:
    linkedin(session, tmp_path, f"Ada,Maiden,{LINK}ada,,Acme,Engineer,05 Oct 2024")
    linkedin(session, tmp_path, f"Ada,Married,{LINK}ada,,Acme,Engineer,05 Oct 2024")
    text = without_contacts(session, "References: Ada Maiden and Ada Married", firsts=False)
    assert "Maiden" not in text and "Married" not in text
