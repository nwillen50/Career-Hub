"""Lists and settings files as students really write them (CH-337). Made-up data."""

from __future__ import annotations

from pathlib import Path

import openpyxl
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Person
from careerhub.core.people import first_name_first
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.core.yamlfile import load_yaml
from careerhub.modules.jobs.filters import apply_filters
from careerhub.modules.jobs.targets import TargetsError, load_targets
from careerhub.modules.network import import_alumni
from careerhub.profile.files import ProfileFileError, load_preferences, load_profile_doc
from careerhub.profile.linkedin import import_connections
from careerhub.profile.models import HardConstraints


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def job(location: str) -> Job:
    company = Company(name="Acme", name_key="acme")
    return Job(company=company, title="Engineer", location=location, structured_fields={})


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def book(path: Path, rows: list[list[object]]) -> openpyxl.Workbook:
    workbook = openpyxl.Workbook()
    for row in rows:
        workbook.active.append(row)
    workbook.save(path)
    return workbook


@pytest.mark.parametrize("line", ["[“Boston, MA”]", "[“Boston, MA”, “Austin, TX”]"])
def test_curly_quotes_do_not_hide_every_job_in_your_city(tmp_path: Path, line: str) -> None:
    path = write(tmp_path / "preferences.yaml", f"hard_constraints:\n  locations: {line}\n")
    try:
        preferences = load_preferences(path)
    except ProfileFileError:
        return  # an error that names the field is fine too
    assert preferences is not None
    assert apply_filters(job("Boston, MA"), None, preferences.hard_constraints).passed


def test_a_field_written_twice_is_an_error(tmp_path: Path) -> None:
    text = (
        "hard_constraints:\n  locations: ['Boston, MA']\n  min_salary_usd: 80000\n"
        "work_rights: [US]\nhard_constraints:\n  hide_no_visa_abroad: true\n"
    )
    with pytest.raises(ProfileFileError, match=r"'hard_constraints' twice \(line 5\)"):
        load_preferences(write(tmp_path / "preferences.yaml", text))


@pytest.mark.parametrize(
    ("header", "row"),
    [
        ("Title,First Name,Last Name,Job Title,Employer", "Dr.,Di,Lee,Recruiter,Acme"),
        ("First Name,Last Name,Job Title,Employer,Contact", "Di,Lee,Recruiter,Acme,di@x.co"),
        ("Name,Organization,Job Title,Employer", "Di Lee,Robotics Club,Recruiter,Acme"),
    ],
)
def test_the_most_exact_column_wins(
    session: Session, tmp_path: Path, header: str, row: str
) -> None:
    import_alumni(session, write(tmp_path / "a.csv", f"{header}\n{row}\n"), "Tufts")
    person = session.scalars(select(Person)).one()
    assert person.company is not None
    found = (person.full_name, person.title, person.company.name)
    assert found == ("Di Lee", "Recruiter", "Acme")


def test_last_name_first_is_the_same_person_as_on_linkedin(
    session: Session, tmp_path: Path
) -> None:
    linkedin = "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
    linkedin += "Di,Lee,https://www.linkedin.com/in/dilee,,Acme,PM,01 Jan 2026\n"
    import_connections(session, write(tmp_path / "Connections.csv", linkedin))
    alumni = write(tmp_path / "a.csv", 'Name,Employer\n"Lee, Di",Acme\n')
    import_alumni(session, alumni, "Tufts")
    assert [p.full_name for p in session.scalars(select(Person))] == ["Di Lee"]


def test_a_hidden_or_cover_sheet_first_is_named(session: Session, tmp_path: Path) -> None:
    workbook = book(tmp_path / "a.xlsx", [["Read me first"]])
    workbook.active.sheet_state = "hidden"
    sheet = workbook.create_sheet("Alumni")
    workbook.active = 1
    for row in (["Name", "Company"], ["Di Lee", "Acme"]):
        sheet.append(row)
    workbook["Sheet"].sheet_state = "hidden"
    workbook.save(tmp_path / "a.xlsx")
    try:
        assert import_alumni(session, tmp_path / "a.xlsx", "Tufts").created == 1
    except ProfileFileError as error:
        assert "--sheet" in str(error)


@pytest.mark.parametrize("name", ["a.xls", "a.numbers"])
def test_a_spreadsheet_that_cannot_be_read_says_so(
    session: Session, tmp_path: Path, name: str
) -> None:
    (tmp_path / name).write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(range(256)) * 20)
    with pytest.raises(ProfileFileError, match=r"xlsx|CSV"):
        import_alumni(session, tmp_path / name, "Tufts")


def test_the_line_in_an_error_is_the_line_in_the_file(tmp_path: Path) -> None:
    path = write(tmp_path / "profile.md", "---\nname: Jane Sample\nskills:\n\t- Python\n---\n")
    with pytest.raises(ProfileFileError, match=r"line 4"):
        load_profile_doc(path)


def test_a_targets_error_says_where(tmp_path: Path) -> None:
    with pytest.raises(TargetsError, match=r"line 3"):
        load_targets(write(tmp_path / "targets.yaml", "targets:\n- name: Acme\n\tenabled: yes\n"))


@pytest.mark.parametrize("place", ["New York, NY", "Washington, DC"])
def test_a_city_without_its_state_still_rejects_other_cities(place: str) -> None:
    constraints = HardConstraints(locations=["Boston"], remote_ok=False)
    assert not apply_filters(job("Chicago, IL"), None, constraints).passed
    assert not apply_filters(job(place), None, constraints).passed


@pytest.mark.parametrize(
    ("written", "name"),
    [
        ("Lee, Di", "Di Lee"),
        ("Lee, Ma", "Ma Lee"),
        ("de la Cruz, Ana", "Ana de la Cruz"),
        ("Lee, Di, MBA", "Di Lee, MBA"),
        ("Di Lee, MBA", "Di Lee, MBA"),
        ("Di Lee", "Di Lee"),
        ("De La Cruz, Ana", "Ana De La Cruz"),
        ("Lee, MA", "Lee, MA"),
        ("Lee,", "Lee,"),
        (", Di", ", Di"),
    ],
)
def test_only_a_last_name_before_a_comma_is_turned_around(written: str, name: str) -> None:
    assert first_name_first(written) == name


def test_someone_saved_last_name_first_is_still_found(session: Session, tmp_path: Path) -> None:
    session.add(Person(full_name="Lee, Di", company=Company(name="Acme", name_key="acme")))
    import_alumni(session, write(tmp_path / "a.csv", 'Name,Employer\n"Lee, Di",Acme\n'), "Tufts")
    assert len(session.scalars(select(Person)).all()) == 1


def test_rows_with_only_a_full_name_are_kept(session: Session, tmp_path: Path) -> None:
    text = "Full Name,First Name,Last Name,Employer\nDi Lee,Di,Lee,Acme\nBo Sample,,,Acme\n"
    report = import_alumni(session, write(tmp_path / "a.csv", text), "Tufts")
    assert (report.created, report.skipped) == (2, 0)


def test_a_list_imported_by_its_full_name_is_not_imported_twice(
    session: Session, tmp_path: Path
) -> None:
    acme = Company(name="Acme", name_key="acme")
    # as the version before this change saved this very file
    session.add(
        Person(full_name="Di Q. Lee", company=acme, origin="alumni_list", how_known="alumni: Tufts")
    )
    session.commit()
    text = "Full Name,First Name,Last Name,Employer\nDi Q. Lee,Di,Lee,Acme\n"
    import_alumni(session, write(tmp_path / "a.csv", text), "Tufts")
    assert [p.full_name for p in session.scalars(select(Person))] == ["Di Q. Lee"]


def test_text_named_xls_is_still_read(session: Session, tmp_path: Path) -> None:
    path = write(tmp_path / "alumni.xls", "Name\tEmployer\nDi Lee\tAcme\n")
    assert import_alumni(session, path, "Tufts").created == 1


def test_a_block_that_builds_on_a_block_with_its_own_value_still_loads() -> None:
    text = "a: &a {x: 1}\nl:\n- - &b\n    <<: *a\n    x: 2\nc:\n  <<: *b\n  y: 3\n"
    assert load_yaml(text)["c"] == {"x": 2, "y": 3}
