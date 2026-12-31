from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.companies import merge_companies
from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Person
from careerhub.core.names import company_key
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.profile import ProfileFileError
from careerhub.profile.linkedin import connections_path, import_connections

NOTES = """Notes:
"When exporting your connections data, you may notice that some email addresses are missing."

"""
HEADER = "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
ROW_A = "Ada,Sample,https://example.com/in/ada,,Acme  Corp,Engineer,05 Oct 2024\n"
ROW_B = "Ben,Example,https://example.com/in/ben,ben@example.com,Globex,Analyst,01 Jan 2023\n"


@pytest.fixture
def session(tmp_path: Path) -> Session:
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def csv_file(tmp_path: Path, *rows: str, notes: str = NOTES) -> Path:
    path = tmp_path / "Connections.csv"
    path.write_text(notes + HEADER + "".join(rows), encoding="utf-8")
    return path


def test_people_and_companies_are_created(tmp_path: Path, session: Session) -> None:
    report = import_connections(session, csv_file(tmp_path, ROW_A, ROW_B))
    assert (report.found, report.created, report.updated) == (True, 2, 0)
    ada = session.scalars(select(Person).where(Person.full_name == "Ada Sample")).one()
    assert ada.title == "Engineer" and ada.origin == "linkedin_export"
    assert ada.company is not None and ada.company.name == "Acme Corp"
    assert ada.email is None


def test_reimport_adds_no_duplicates(tmp_path: Path, session: Session) -> None:
    path = csv_file(tmp_path, ROW_A, ROW_B)
    import_connections(session, path)
    again = import_connections(session, path)
    assert (again.created, again.updated, again.unchanged) == (0, 0, 2)
    assert len(session.scalars(select(Person)).all()) == 2
    assert len(session.scalars(select(Company)).all()) == 2


def test_a_changed_title_is_updated_but_user_notes_are_kept(
    tmp_path: Path, session: Session
) -> None:
    import_connections(session, csv_file(tmp_path, ROW_A))
    ada = session.scalars(select(Person)).one()
    ada.notes, ada.how_known = "met at a fair", "former teammate"
    session.commit()
    promoted = ROW_A.replace("Engineer", "Senior Engineer")
    report = import_connections(session, csv_file(tmp_path, promoted))
    assert report.updated == 1
    session.refresh(ada)
    assert ada.title == "Senior Engineer"
    assert (ada.notes, ada.how_known) == ("met at a fair", "former teammate")


def test_nobody_is_deleted_when_missing_from_a_new_export(tmp_path: Path, session: Session) -> None:
    import_connections(session, csv_file(tmp_path, ROW_A, ROW_B))
    import_connections(session, csv_file(tmp_path, ROW_A))
    assert len(session.scalars(select(Person)).all()) == 2


def test_companies_match_ignoring_case_and_spacing(tmp_path: Path, session: Session) -> None:
    session.add(Company(name="Acme Corp", name_key="acme"))
    session.commit()
    import_connections(session, csv_file(tmp_path, ROW_A.replace("Acme  Corp", "ACME corp")))
    assert len(session.scalars(select(Company)).all()) == 1
    assert company_key("  Acme   Corp ") == "acme"


def test_rows_without_a_name_are_skipped_and_blank_company_is_none(
    tmp_path: Path, session: Session
) -> None:
    rows = (",,https://example.com/in/x,,Acme,Boss,01 Jan 2020\n", "Cy,Free,,,,,01 Jan 2020\n")
    report = import_connections(session, csv_file(tmp_path, *rows))
    assert (report.created, report.skipped) == (1, 1)
    assert session.scalars(select(Person)).one().company is None


def test_same_name_with_different_urls_are_different_people(
    tmp_path: Path, session: Session
) -> None:
    other = ROW_A.replace("/in/ada", "/in/ada2")
    report = import_connections(session, csv_file(tmp_path, ROW_A, other))
    assert report.created == 2


def test_missing_file_is_reported_not_raised(tmp_path: Path, session: Session) -> None:
    assert import_connections(session, tmp_path / "nope.csv").found is False


def test_file_without_a_header_is_an_error(tmp_path: Path, session: Session) -> None:
    path = tmp_path / "Connections.csv"
    path.write_text("just,some,text\n1,2,3\n", encoding="utf-8")
    with pytest.raises(ProfileFileError, match="header row"):
        import_connections(session, path)


def test_byte_order_mark_is_ignored(tmp_path: Path, session: Session) -> None:
    path = tmp_path / "Connections.csv"
    path.write_text(HEADER + ROW_A, encoding="utf-8-sig")
    assert import_connections(session, path).created == 1


def test_default_location(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    assert connections_path() == tmp_path / "inputs" / "linkedin" / "Connections.csv"


def test_a_blank_email_never_erases_one_the_user_typed(session: Session, tmp_path: Path) -> None:
    path = csv_file(tmp_path, ROW_A)
    import_connections(session, path)
    person = session.scalars(select(Person)).one()
    person.email = "ada@typed.example"
    session.commit()
    assert import_connections(session, path).unchanged == 1
    assert person.email == "ada@typed.example"


@pytest.mark.parametrize("encoding", ["utf-8-sig", "cp1252", "utf-16"])
@pytest.mark.parametrize("delimiter", [",", ";", "\t"])
def test_a_file_saved_again_by_a_spreadsheet_is_read(
    session: Session, tmp_path: Path, encoding: str, delimiter: str
) -> None:
    text = (NOTES + HEADER + ROW_A.replace("Ada", "Zoë")).replace(",", delimiter)
    path = tmp_path / "Connections.csv"
    path.write_bytes(text.replace("\n", "\r\n").encode(encoding))
    assert import_connections(session, path).created == 1
    assert session.scalars(select(Person.full_name)).one() == "Zoë Sample"


def test_quoted_headers_and_line_breaks_inside_a_title_are_read(
    session: Session, tmp_path: Path
) -> None:
    header = ",".join(f'"{name}"' for name in HEADER.strip().split(",")) + "\n"
    row = 'Ada,Sample,,,Acme,"Lead\u2028Engineer,\nPlatform",05 Oct 2024\n'
    path = tmp_path / "Connections.csv"
    path.write_text(NOTES + header + row + ROW_B, encoding="utf-8")
    assert import_connections(session, path).created == 2
    names = session.scalars(select(Person.full_name).order_by(Person.full_name)).all()
    assert names == ["Ada Sample", "Ben Example"]


def test_a_quote_that_never_ends_is_a_clear_error(session: Session, tmp_path: Path) -> None:
    path = csv_file(tmp_path, 'Ada,"Sample' + ROW_B * 3000)
    with pytest.raises(ProfileFileError, match="line 5 and never closes it"):
        import_connections(session, path)


def test_the_import_uses_the_users_company_aliases(session: Session, tmp_path: Path) -> None:
    aliases = {company_key("Acme Corp"): company_key("Globex")}
    import_connections(session, csv_file(tmp_path, ROW_A, ROW_B), aliases)
    assert len(session.scalars(select(Company)).all()) == 1


def test_hub_people_import_linkedin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bug CH-231: the import was built, but no command ran it."""
    from careerhub.cli import main
    from careerhub.core.secrets import InMemoryKeyStore

    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    store = InMemoryKeyStore()
    assert main(["people", "import-linkedin"], store) == 1
    assert "Connections.csv" in capsys.readouterr().out
    connections_path().parent.mkdir(parents=True)
    csv_file(tmp_path, ROW_A, ROW_B).rename(connections_path())
    assert main(["people", "import-linkedin"], store) == 0
    assert "added 2, updated 0" in capsys.readouterr().out
    assert main(["people", "import-linkedin", str(connections_path())], store) == 0
    assert "added 0, updated 0, unchanged 2" in capsys.readouterr().out
    assert main(["people", "find", "ada"], store) == 0
    assert "Ada Sample" in capsys.readouterr().out


def test_people_from_another_list_are_matched_and_keep_what_linkedin_leaves_blank(
    session: Session, tmp_path: Path
) -> None:
    acme, globex = Company(name="Acme", name_key="acme"), Company(name="Globex", name_key="globex")
    ada = Person(full_name="Ada Sample", company=acme, title="Engineer", origin="alumni_list",
                 profile_url="https://example.com/in/ada")  # fmt: skip
    ben = Person(full_name="Ben Example", company=globex, origin="alumni_list")
    session.add_all([ada, ben])
    session.commit()
    blank = "Ada,Sample,https://example.com/in/ada,,,,05 Oct 2024\n"
    assert import_connections(session, csv_file(tmp_path, blank, ROW_B)).created == 0
    assert (ada.company, ada.title) == (acme, "Engineer")
    assert ben.profile_url == "https://example.com/in/ben" and ben.title == "Analyst"


def test_an_address_that_appears_later_is_saved_and_follows_the_person(
    session: Session, tmp_path: Path
) -> None:
    for row in (ROW_A.replace("https://example.com/in/ada", ""), ROW_A, ROW_A.replace("Acme", "Z")):
        import_connections(session, csv_file(tmp_path, row))
    assert session.scalars(select(Person)).one().profile_url == "https://example.com/in/ada"


def test_an_alias_added_later_does_not_duplicate_people(session: Session, tmp_path: Path) -> None:
    path = csv_file(tmp_path, ROW_A.replace("https://example.com/in/ada", ""))
    import_connections(session, path)
    aliases = {company_key("Acme Corp"): company_key("Globex")}
    assert import_connections(session, path, aliases).created == 0
    person = session.scalars(select(Person)).one()
    assert person.company is not None and person.company.name_key == company_key("Globex")


def test_old_mac_line_endings_are_read(session: Session, tmp_path: Path) -> None:
    path = tmp_path / "Connections.csv"
    path.write_bytes((NOTES + HEADER + ROW_A + ROW_B).replace("\n", "\r").encode())
    assert import_connections(session, path).created == 2


def test_a_folder_instead_of_a_file_is_a_clear_error(session: Session, tmp_path: Path) -> None:
    with pytest.raises(ProfileFileError, match="can't be opened"):
        import_connections(session, tmp_path)


def test_a_merged_company_does_not_duplicate_people(session: Session, tmp_path: Path) -> None:
    path = csv_file(tmp_path, ROW_A.replace("https://example.com/in/ada", ""), ROW_B)
    import_connections(session, path)
    acme, globex = session.scalars(select(Company).order_by(Company.name)).all()
    merge_companies(session, globex, acme)
    session.commit()
    for _ in range(2):
        assert import_connections(session, path).created == 0
    assert len(session.scalars(select(Person)).all()) == 2
