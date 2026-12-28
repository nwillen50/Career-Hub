"""Nothing the user made is lost by a restore, an import or an undone merge (CH-321)."""

from __future__ import annotations

import errno
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.cli import main
from careerhub.core import storage
from careerhub.core.backup import RestoreError, backup_database, list_backups, restore_backup
from careerhub.core.companies import merge_companies, split_company
from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Person, Source
from careerhub.core.secrets import DATABASE_KEY_NAME, InMemoryKeyStore
from careerhub.core.storage import DataMissingError, WrongKeyError, open_database, session_factory
from careerhub.modules.jobs.store import dedupe_key
from careerhub.modules.network import import_alumni
from careerhub.profile.linkedin import import_connections
from careerhub.web.app import create_app, make_session_opener

NOON = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


@pytest.fixture
def store() -> InMemoryKeyStore:
    return InMemoryKeyStore()


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: InMemoryKeyStore) -> Path:
    """A data folder (with a space in its name, as on a Mac), one person saved, and a backup."""
    folder = tmp_path / "Career Hub"
    folder.mkdir()
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(folder))
    engine = open_database(store)
    migrate(engine)
    with session_factory(engine)() as session:
        session.add(Person(full_name="Ada Sample"))
        session.commit()
    backup_database(engine, now=NOON)
    engine.dispose()
    return folder


@pytest.fixture
def session(data: Path, store: InMemoryKeyStore) -> Any:
    with session_factory(open_database(store))() as opened:
        yield opened


def people(store: InMemoryKeyStore) -> list[str]:
    engine = open_database(store)
    with session_factory(engine)() as session:
        found = list(session.scalars(select(Person.full_name)))
    engine.dispose()
    return found


def test_a_missing_database_is_never_replaced_by_an_empty_one(
    data: Path, store: InMemoryKeyStore, capsys: pytest.CaptureFixture[str]
) -> None:
    for path in data.glob("careerhub.db*"):
        path.unlink()
    storage._OPENED.clear()  # as in a new process
    assert main(["nightly"], store) == 1
    assert "hub backup restore" in "".join(capsys.readouterr())
    assert not (data / "careerhub.db").exists() and len(list_backups()) == 1
    (data / "backups").rename(data / "old backups")  # starting over on purpose still works
    assert people_after_start(store) == []


def people_after_start(store: InMemoryKeyStore) -> list[str]:
    storage._OPENED.clear()  # as in a new process
    engine = open_database(store)
    migrate(engine)
    engine.dispose()
    return people(store)


def test_no_new_key_is_made_for_a_database_that_has_one(data: Path) -> None:
    empty = InMemoryKeyStore()
    with pytest.raises(DataMissingError, match="has no key"):
        open_database(empty)
    assert empty.get(DATABASE_KEY_NAME) is None


@pytest.mark.parametrize("live_is_there", [True, False])
def test_the_printed_commands_switch_to_the_restored_copy(
    data: Path,
    store: InMemoryKeyStore,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    live_is_there: bool,
) -> None:
    with session_factory(open_database(store))() as session:
        session.add(Person(full_name="Added Later"))
        session.commit()
    if not live_is_there:
        for path in data.glob("careerhub.db*"):
            path.unlink()
    target = tmp_path / "check me"
    assert main(["backup", "restore", str(list_backups()[0]), "--to", str(target)], store) == 0
    commands = capsys.readouterr().out.partition("then run:\n")[2]
    if live_is_there:  # a copy that fails leaves the live file where it is
        broken = commands.replace("cp '", "cp '/nowhere", 1)
        assert subprocess.run(["sh", "-c", broken], capture_output=True).returncode != 0
        assert sorted(people(store)) == ["Ada Sample", "Added Later"]
    subprocess.run(["sh", "-c", commands], check=True)
    assert people(store) == ["Ada Sample"]


def test_runs_by_hand_in_one_day_do_not_push_out_the_older_days(
    data: Path, store: InMemoryKeyStore
) -> None:
    engine = open_database(store)
    for day in range(1, 5):
        backup_database(engine, keep=3, now=NOON + timedelta(days=day))
    for hour in range(1, 8):
        backup_database(engine, keep=3, now=NOON + timedelta(days=4, hours=hour))
    names = [path.name[10:] for path in list_backups()]
    assert names == [
        "20261022T120000Z.db",
        "20261023T120000Z.db",
        "20261024T170000Z.db",
        "20261024T180000Z.db",
        "20261024T190000Z.db",
    ]


@pytest.mark.parametrize("where", ["start", "middle", "cut"])
def test_a_damaged_backup_is_said_to_be_damaged(
    data: Path, store: InMemoryKeyStore, tmp_path: Path, where: str
) -> None:
    backup = list_backups()[0]
    good = backup.read_bytes()
    at = {"start": 100, "middle": len(good) // 2}.get(where, 0)
    bad = good[: len(good) // 2] if where == "cut" else good[:at] + b"x" * 9000 + good[at + 9000 :]
    backup.write_bytes(bad)
    key = store.get(DATABASE_KEY_NAME)
    assert key is not None
    with pytest.raises((RestoreError, WrongKeyError), match="older one|integrity check"):
        restore_backup(backup, tmp_path / "new", key)
    assert not (tmp_path / "new").exists()


def test_a_full_disk_during_a_restore_is_told(
    data: Path,
    store: InMemoryKeyStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def full(*args: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(shutil, "copyfile", full)
    backup = str(list_backups()[0])
    assert main(["backup", "restore", backup, "--to", str(tmp_path / "new")], store) == 1
    assert "No space left on device" in capsys.readouterr().out


def test_an_undone_merge_keeps_a_copy_linked_to_the_job_you_applied_to(session: Session) -> None:
    acme, old = (Company(name=n, name_key=n.lower()) for n in ("Acme", "Oldco"))
    sources = [Source(kind=k, name=k, url=f"https://{k}.example") for k in ("a", "b")]
    session.add_all([acme, old, *sources])
    session.flush()
    jobs = []
    for number, (source, place) in enumerate([(sources[0], None), (sources[1], "Boston, MA")]):
        job = Job(
            company_id=old.id,
            source_id=source.id,
            external_id=str(number),
            title="Data Analyst",
            url=f"https://example.com/{number}",
            location=place,
            dedupe_key=dedupe_key("Oldco", "Data Analyst", place),
            first_seen_at=NOON,
            last_seen_at=NOON,
        )
        session.add(job)
        session.flush()
        jobs.append(job)
    jobs[1].duplicate_of_id = jobs[0].id
    session.commit()
    merge_companies(session, acme, old)
    split_company(session, acme, "Oldco")
    assert jobs[0].company_id == jobs[1].company_id != acme.id
    assert jobs[1].duplicate_of_id == jobs[0].id


def test_an_email_you_corrected_survives_the_next_import(session: Session, tmp_path: Path) -> None:
    path = tmp_path / "Connections.csv"
    header = "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
    row = "Bo,Sample,https://www.linkedin.com/in/bo,bo@old.example,Acme,Analyst,01 Jan 2026\n"
    path.write_text(header + row)
    import_connections(session, path)
    person = session.scalars(select(Person).where(Person.full_name == "Bo Sample")).one()
    assert person.email == "bo@old.example"
    person.email = "bo@home.example"
    session.commit()
    import_connections(session, path)
    assert person.email == "bo@home.example"


def _alumni(session: Session, tmp_path: Path, *rows: str, group: str = "Example College") -> Any:
    path = tmp_path / "alumni.csv"
    path.write_text("\n".join(["Name,Company,Title,Email,Class Year", *rows]) + "\n")
    return import_alumni(session, path, group)


def test_two_alumni_with_one_name_at_one_employer_stay_two(
    session: Session, tmp_path: Path
) -> None:
    rows = [
        "John Smith,Google,Engineer,john98@example.com,1998",
        "John Smith,Google,Analyst,john21@example.com,2021",
        "Wei Chen,Google,Engineer,,2015",
        "Wei Chen,Google,Analyst,,2022",
        "Ana Poe,Google,Engineer,ana1@example.com,",
        "Ana Poe,Google,Analyst,ana2@example.com,",
    ]
    assert _alumni(session, tmp_path, *rows).created == 6
    again = _alumni(session, tmp_path, *rows)
    assert (again.created, again.unchanged, again.moved) == (0, 6, 0)


def test_an_updated_alumni_list_moves_a_person_and_an_old_one_does_not_move_them_back(
    session: Session, tmp_path: Path
) -> None:
    old, new = "Kim Poe,Acme,Analyst,kim@example.com,2015", "Kim Poe,Beta,Lead,kim@example.com,2015"
    _alumni(session, tmp_path, old)
    kim = session.scalars(select(Person).where(Person.full_name == "Kim Poe")).one()
    kim.notes = f"{kim.notes}\nMet at the fair."
    assert _alumni(session, tmp_path, new).moved == 1
    assert kim.company is not None and (kim.company.name, kim.title) == ("Beta", "Lead")
    assert "Met at the fair." in (kim.notes or "")
    acme = session.scalars(select(Company).where(Company.name == "Acme")).one()
    bigger = Company(name="Acme Group", name_key="acme group")
    session.add(bigger)
    session.commit()
    merge_companies(session, bigger, acme)  # their old employer goes by another name now
    report = _alumni(session, tmp_path, old)
    assert (report.created, report.moved) == (0, 0) and kim.company.name == "Beta"
    report = _alumni(session, tmp_path, "Kim Poe,Acme,Analyst,,2015")
    assert report.created == 0


@pytest.mark.parametrize(
    ("one", "two"), [("05/1998", "05/2004"), ("1998-05-17", "2004-05-16"), ("BA '98", "MBA '04")]
)
def test_a_class_year_written_as_a_date_tells_namesakes_apart(
    session: Session, tmp_path: Path, one: str, two: str
) -> None:
    rows = (f"Lee Poe,Acme,Analyst,,{one}", f"Lee Poe,Acme,Lead,,{two}")
    assert _alumni(session, tmp_path, *rows).created == 2


def test_another_groups_older_list_moves_nobody(session: Session, tmp_path: Path) -> None:
    beta = "Kim Poe,Beta,Lead,kim@example.com,2015"
    acme = "Kim Poe,Acme,Analyst,kim@example.com,2015"
    _alumni(session, tmp_path, beta)
    for group in ("Business School", "Business School", "Example College"):
        rows = acme if group == "Business School" else beta
        assert _alumni(session, tmp_path, rows, group=group).moved == 0
    kim = session.scalars(select(Person).where(Person.full_name == "Kim Poe")).one()
    assert kim.company is not None and kim.company.name == "Beta"
    # one list with a row for each job, the newest first
    _alumni(session, tmp_path, beta.replace("Kim", "Lee"), acme.replace("Kim", "Lee"))
    lee = session.scalars(select(Person).where(Person.full_name == "Lee Poe")).one()
    assert lee.company is not None and lee.company.name == "Beta"


def test_someone_in_two_groups_with_two_class_years_stays_one(
    session: Session, tmp_path: Path
) -> None:
    ba, mba = "Ona Poe,Acme,Analyst,,1998", "Ona Poe,Acme,Analyst,,2004"
    assert _alumni(session, tmp_path, ba).created == 1
    for _ in range(3):
        assert _alumni(session, tmp_path, mba, group="Business School").created == 0
        assert _alumni(session, tmp_path, ba).created == 0
    ona = session.scalars(select(Person).where(Person.full_name == "Ona Poe")).one()
    assert (ona.notes or "").count("class year") == 2


def test_two_alumni_with_the_name_of_a_connection_stay_two(
    session: Session, tmp_path: Path
) -> None:
    google = Company(name="Google", name_key="google")
    session.add(Person(full_name="Wei Chen", company=google, origin="linkedin_export"))
    session.commit()
    rows = ("Wei Chen,Google,Engineer,,'15", "Wei Chen,Google,Analyst,,'22")
    report = _alumni(session, tmp_path, *rows)
    assert (report.created, report.tagged) == (1, 1)
    again = _alumni(session, tmp_path, *rows)
    assert (again.created, again.unchanged) == (0, 2)


def test_a_database_moved_away_while_the_app_runs_is_not_replaced(
    data: Path, store: InMemoryKeyStore
) -> None:
    engine = open_database(store, one_connection_per_use=True)
    with engine.connect():
        pass
    for path in data.glob("careerhub.db*"):
        path.unlink()
    with pytest.raises(DataMissingError, match="no empty one"), engine.connect():
        pass
    shutil.rmtree(data / "backups")  # nor by another part of the app, with no backup to go by
    with pytest.raises(DataMissingError):
        open_database(store)
    assert not list(data.glob("careerhub.db*"))


def test_the_app_says_that_its_database_went_missing(data: Path, store: InMemoryKeyStore) -> None:
    app = create_app("t", 8000, lambda: True, make_session_opener(store), store, lambda: False)
    page = TestClient(app, base_url="http://127.0.0.1:8000", raise_server_exceptions=False)
    assert page.get("/?t=t").status_code == 200
    for path in data.glob("careerhub.db*"):
        path.unlink()
    reply = page.get("/contacts")
    assert reply.status_code == 503 and "hub backup list" in reply.text
    assert not list(data.glob("careerhub.db*"))


def test_files_that_are_no_backups_do_not_stop_a_first_start(data: Path) -> None:
    for path in [*data.glob("careerhub.db*"), *list_backups()]:
        path.unlink()
    (data / "backups" / "careerhub-old copy.db").write_text("mine")
    (data / "backups" / "careerhub-20260101T000000Z.db").touch()  # left by an older version
    assert people_after_start(InMemoryKeyStore()) == []


KIM = select(Person).where(Person.full_name == "Kim Poe")
TWO_DEGREES = [f"Kim Poe,Acme,Analyst,kim@alum.example,{year}" for year in (2010, 2014)]


@pytest.mark.parametrize("saved", [None, "kim@home.example"])
@pytest.mark.parametrize("rows", [TWO_DEGREES, TWO_DEGREES[:1] * 2])
def test_two_rows_with_one_email_are_the_connection_you_have(
    session: Session, tmp_path: Path, saved: str | None, rows: list[str]
) -> None:
    acme = Company(name="Acme", name_key="acme")
    session.add(Person(full_name="Kim Poe", company=acme, email=saved, origin="linkedin_export"))
    session.commit()
    assert _alumni(session, tmp_path, *rows).created == 0
    assert session.scalars(KIM).one().email == saved


def test_a_corrected_email_does_not_split_a_person_listed_twice(
    session: Session, tmp_path: Path
) -> None:
    assert _alumni(session, tmp_path, *TWO_DEGREES).created == 1
    session.scalars(KIM).one().email = "kim@new.example"
    session.commit()
    assert _alumni(session, tmp_path, *TWO_DEGREES).created == 0


def test_a_link_says_more_than_an_office_email(session: Session, tmp_path: Path) -> None:
    acme = Company(name="Acme", name_key="acme")
    links = [f"https://www.linkedin.com/in/maria-garcia-{n}" for n in (1, 2)]
    for link in links:
        session.add(
            Person(
                full_name="Maria Garcia", company=acme, origin="linkedin_export", profile_url=link
            )
        )
    session.commit()
    path = tmp_path / "club.csv"
    rows = "".join(f"Maria Garcia,Acme,office@acme.example,{link}\n" for link in links)
    path.write_text("Name,Company,Email,URL\n" + rows)
    assert import_alumni(session, path, "Club").tagged == 2
