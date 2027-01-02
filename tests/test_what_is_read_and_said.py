"""What imports, files and a night's summary say (the gaps of a mutation pass). Made-up data."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_pipeline import env, handler  # noqa: F401  (env is a fixture)

from careerhub.catchup import decide as decide_catch_up
from careerhub.catchup import missed_night, record_skip
from careerhub.core.migrate import migrate
from careerhub.core.models import Person, ProfileExtraction, Source
from careerhub.core.secrets import InMemoryKeyStore, new_database_key
from careerhub.core.settings import Settings
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.adapters import ADAPTERS
from careerhub.modules.network import import_alumni
from careerhub.modules.network.layouts import read_table
from careerhub.modules.proposals import PreferenceChange, ProposalError, propose, reject
from careerhub.pipeline import run_refresh
from careerhub.profile.documents import latex_to_text
from careerhub.profile.facts import accepted_facts, new_education
from careerhub.profile.linkedin import import_connections
from careerhub.profile.models import ProfileDoc


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def written(folder: Path, text: str) -> Path:
    path = folder / "list.csv"
    path.write_text(text)
    return path


# --- People


def test_a_degree_program_is_not_the_group_you_named(session: Session, tmp_path: Path) -> None:
    path = written(tmp_path, "Name,Employer,Program\nAda Sample,Acme,Computer Science\n")
    import_alumni(session, path, "Northfield College")
    assert session.scalars(select(Person)).one().how_known == "alumni: Northfield College"


def test_a_profile_link_in_the_wrong_row_joins_nobody(session: Session, tmp_path: Path) -> None:
    link = "https://www.linkedin.com/in/michael-chen"
    text = f"Name,Employer,LinkedIn\nMichael Chen,Acme,{link}\nPriya Nair,Beta,{link}\n"
    report = import_alumni(session, written(tmp_path, text), "Northfield College")
    assert report.created == 2


def test_an_alumni_list_does_not_move_someone_linkedin_gave(
    session: Session, tmp_path: Path
) -> None:
    """LinkedIn is newer than most lists, also when the person was in this list before."""
    header = "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
    link = "https://www.linkedin.com/in/ada-sample"
    import_connections(
        session, written(tmp_path, f"{header}Ada,Sample,{link},,Beta,Lead,01 Jan 2026\n")
    )
    older = written(tmp_path, f"Name,Employer,LinkedIn\nAda Sample,Acme,{link}\n")
    for _ in range(2):  # the first time adds the list's own note
        assert import_alumni(session, older, "Northfield College").moved == 0
    ada = session.scalars(select(Person)).one()
    assert ada.company is not None and ada.company.name == "Beta"


def test_a_title_row_with_a_known_word_is_not_the_header(tmp_path: Path) -> None:
    table = read_table(written(tmp_path, "Club,,\nName,Employer,Title\nAda Sample,Acme,Lead\n"))
    assert (table.header_row, len(table.rows)) == (2, 1)
    assert table.person_name(table.rows[0]) == "Ada Sample"


def test_a_contact_column_does_not_replace_first_and_last_names(tmp_path: Path) -> None:
    text = "First Name,Last Name,Contact,Employer\nAda,Sample,ada@example.com,Acme\n"
    table = read_table(written(tmp_path, text))
    assert table.person_name(table.rows[0]) == "Ada Sample"


def test_linkedin_without_a_company_is_not_a_namesake_at_work(
    session: Session, tmp_path: Path
) -> None:
    """Two people called Ada Sample: one at Acme, one who gives no employer and no link."""
    header = "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
    import_connections(session, written(tmp_path, f"{header}Ada,Sample,,,Acme,Lead,1 Jan 2026\n"))
    import_connections(session, written(tmp_path, f"{header}Ada,Sample,,,,,2 Jan 2026\n"))
    people = session.scalars(select(Person).order_by(Person.id)).all()
    assert [p.company.name if p.company else None for p in people] == ["Acme", None]


# --- Resume and transcript


def accept_facts(session: Session, kind: str, facts: dict[str, Any]) -> None:
    session.add(
        ProfileExtraction(
            kind=kind, file_sha256=kind, prompt_version=2, facts=facts, status="accepted",
            model_used="x/y",
        )
    )  # fmt: skip
    session.commit()


def test_a_transcript_without_a_gpa_keeps_the_resumes(session: Session) -> None:
    accept_facts(session, "resume", {"gpa": 3.8})
    accept_facts(session, "transcript", {"courses": [{"title": "Statics"}]})
    facts = accepted_facts(session)
    assert facts is not None and facts.gpa == 3.8


def test_a_typed_degree_that_cannot_be_read_is_not_listed_twice(session: Session) -> None:
    accept_facts(
        session, "resume", {"education": [{"school": "Northfield College", "degree": "BS Physics"}]}
    )
    facts = accepted_facts(session)
    typed = {"name": "Ada", "education": [{"school": "Northfield College", "degree": "Physics"}]}
    assert facts is not None and new_education(facts, ProfileDoc.model_validate(typed)) == []


def test_the_other_half_of_a_switched_off_part_is_read() -> None:
    source = "\\iffalse Old job \\else New job \\fi End"
    assert latex_to_text(source).split() == ["New", "job", "End"]


# --- Nights


@pytest.fixture
def mac_in_new_york(monkeypatch: pytest.MonkeyPatch) -> Any:
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "America/New_York")
        time.tzset()
        yield
    time.tzset()


def test_a_skip_told_after_midnight_belongs_to_the_evening_before(
    session: Session, mac_in_new_york: None
) -> None:
    """Due at 23:00, started by macOS at 00:30: it may be caught up until 08:00, not a day more."""
    settings = Settings(nightly_run_time="23:00", catchup_until="08:00")
    skipped = datetime(2027, 1, 6, 5, 30, tzinfo=UTC)
    record_skip(session, skipped)
    assert decide_catch_up(session, skipped + timedelta(hours=7), "ac", settings).run
    assert not decide_catch_up(session, skipped + timedelta(hours=10), "ac", settings).run


def test_a_skip_of_last_week_is_no_news(session: Session) -> None:
    now = datetime(2027, 1, 6, 12, 0, tzinfo=UTC)
    record_skip(session, now - timedelta(days=4))
    assert missed_night(session, now, Settings()) is None


def test_a_model_that_charges_only_for_answers_is_not_free(env: Any) -> None:  # noqa: F811
    provider = {
        "name": "paid", "kind": "openai", "model": "m", "base_url": "https://api.example.com/v1",
        "input_per_mtok": 0, "output_per_mtok": 2,
    }  # fmt: skip
    settings = Settings.model_validate(
        {"providers": [provider], "model_routes": {"extract": ["paid"]}}
    )
    store = InMemoryKeyStore()
    store.set("api-key-paid", "k")
    assert run_refresh(env[0], store, settings, handler()).extracted == 0


def test_a_board_that_breaks_the_reader_is_marked_failing(
    env: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_: Any) -> None:
        raise RuntimeError

    monkeypatch.setitem(ADAPTERS, "greenhouse", broken)
    report = run_refresh(env[0], InMemoryKeyStore(), Settings(), handler())
    assert not any("your filters" in note for note in report.notes)  # there was no job to remove
    with session_factory(env[0])() as session:
        board = session.scalars(select(Source).where(Source.kind == "greenhouse")).one()
        assert board.health == "failing"


# --- Suggestions


def test_a_declined_suggestion_comes_back_after_its_days(session: Session) -> None:
    now = datetime(2027, 1, 6, 12, 0, tzinfo=UTC)
    change = PreferenceChange(key="excluded_title_words", action="add", value="Sales")
    days = Settings().proposal_repeat_days
    reject(session, propose(session, change, now).id, now)
    with pytest.raises(ProposalError, match="declined"):
        propose(session, change, now + timedelta(days=days, minutes=-1))
    assert propose(session, change, now + timedelta(days=days)).status == "pending"
