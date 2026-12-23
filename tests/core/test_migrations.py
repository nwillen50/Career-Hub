"""The models and the migrations must never drift apart, and the core tables must behave."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, func, insert, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import (
    Assessment,
    Base,
    Company,
    Interaction,
    Job,
    LLMUsage,
    Person,
    Proposal,
    RunLog,
    Source,
    utcnow,
)
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory

CORE_TABLES = {"company", "person", "interaction", "source", "proposal", "run_log"}


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    db = open_engine(tmp_path / "careerhub.db", new_database_key())
    migrate(db)
    return db


def test_migrations_create_every_core_table(engine: Engine) -> None:
    assert CORE_TABLES <= set(inspect(engine).get_table_names())


def test_models_and_migrations_agree(engine: Engine) -> None:
    """If this fails, a model changed without a migration: run `migrate new` and read the file."""
    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_type": True})
        assert compare_metadata(context, Base.metadata) == []


def test_every_table_is_in_the_metadata() -> None:
    assert CORE_TABLES <= set(Base.metadata.tables)


def test_people_interactions_and_times_round_trip(engine: Engine) -> None:
    when = datetime(2026, 10, 1, 15, 30, tzinfo=UTC)
    with session_factory(engine)() as session:
        company = Company(name="Acme", name_key="acme")
        person = Person(full_name="Sample Person", company=company)
        person.interactions.append(Interaction(occurred_at=when, channel="email"))
        session.add(company)
        session.commit()
        session.expire_all()
        loaded = session.get(Person, person.id)
        assert loaded is not None
        assert loaded.company is not None and loaded.company.name == "Acme"
        assert loaded.interactions[0].occurred_at == when


def test_company_names_are_unique(engine: Engine) -> None:
    with session_factory(engine)() as session:
        session.add_all(
            [Company(name="Acme", name_key="acme"), Company(name="ACME", name_key="acme")]
        )
        with pytest.raises(IntegrityError):
            session.commit()


def test_status_columns_reject_unknown_words(engine: Engine) -> None:
    for row in (
        Source(kind="greenhouse", name="Acme", url="https://example.com/acme", status="bogus"),
        Proposal(kind="source", title="Add Acme", status="bogus"),
        RunLog(step="fetch", started_at=utcnow(), status="bogus"),
    ):
        with session_factory(engine)() as session:
            session.add(row)
            with pytest.raises(IntegrityError):
                session.commit()


def test_new_sources_and_proposals_wait_for_the_user(engine: Engine) -> None:
    with session_factory(engine)() as session:
        source = Source(kind="greenhouse", name="Acme", url="https://example.com/acme")
        proposal = Proposal(kind="source", title="Add Acme")
        session.add_all([source, proposal])
        session.commit()
        assert source.status == "proposed" and source.decided_at is None
        assert proposal.status == "pending" and proposal.decided_at is None


def test_migration_can_be_undone(tmp_path: Path) -> None:
    from alembic import command

    from careerhub.core import migrate as migrate_module

    db = open_engine(tmp_path / "down.db", new_database_key())
    migrate(db)
    config = migrate_module._config()
    with db.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "base")
    assert not CORE_TABLES & set(inspect(db).get_table_names())


def _run(db: Engine, action: str, revision: str) -> None:
    """Run an Alembic upgrade or downgrade on `db` to `revision`."""
    from alembic import command

    from careerhub.core import migrate as migrate_module

    config = migrate_module._config()
    with db.begin() as connection:
        config.attributes["connection"] = connection
        getattr(command, action)(config, revision)


FIRST_REVISION = "65854b590acb"


def test_prd_fields_round_trip(engine: Engine) -> None:
    when = datetime(2026, 10, 1, 15, 30, tzinfo=UTC)
    with session_factory(engine)() as session:
        company = Company(
            name="Acme",
            name_key="acme",
            domains=["acme.com", "acme.io"],
            ats_board_ids={"greenhouse": "acme"},
            size="201-500",
            industry="Software",
        )
        person = Person(
            full_name="Sample Person",
            company=company,
            how_known="alumni club",
            last_contact_at=when,
        )
        person.interactions.append(
            Interaction(occurred_at=when, channel="email", follow_up_due=when)
        )
        source = Source(
            kind="greenhouse",
            name="Acme",
            url="https://example.com/acme",
            config={"board": "acme"},
            last_fetched_at=when,
        )
        proposal = Proposal(
            kind="source", title="Add Acme", origin="agent", target="source_list", diff="+ acme"
        )
        run = RunLog(step="fetch", started_at=when, cost_usd=0.25)
        session.add_all([person, source, proposal, run])
        session.commit()
        session.expire_all()
        assert company.domains == ["acme.com", "acme.io"]
        assert company.ats_board_ids == {"greenhouse": "acme"}
        assert person.last_contact_at == when and person.how_known == "alumni club"
        assert person.interactions[0].follow_up_due == when
        assert source.config == {"board": "acme"} and source.health == "unknown"
        assert proposal.origin == "agent" and proposal.diff == "+ acme"
        assert run.cost_usd == 0.25


def test_new_defaults_are_empty(engine: Engine) -> None:
    with session_factory(engine)() as session:
        company = Company(name="Acme", name_key="acme")
        run = RunLog(step="fetch", started_at=utcnow())
        session.add_all([company, run])
        session.commit()
        assert company.domains == [] and company.ats_board_ids == {}
        assert run.cost_usd == 0.0


def test_new_word_columns_reject_unknown_words(engine: Engine) -> None:
    for row in (
        Source(kind="greenhouse", name="A", url="https://example.com/a", health="bogus"),
        Proposal(kind="source", title="A", origin="bogus"),
        Proposal(kind="source", title="A", target="bogus"),
        Proposal(kind="source", title="A", status="dismissed"),
    ):
        with session_factory(engine)() as session:
            session.add(row)
            with pytest.raises(IntegrityError):
                session.commit()


def test_upgrade_keeps_existing_rows_and_moves_domain_and_status(tmp_path: Path) -> None:
    """A database created at the first revision upgrades without losing or breaking rows."""
    db = open_engine(tmp_path / "old.db", new_database_key())
    _run(db, "upgrade", FIRST_REVISION)
    now = "2026-10-01 00:00:00"
    with db.begin() as connection:
        for sql in (
            f"INSERT INTO company (name, name_key, domain, created_at, updated_at) "
            f"VALUES ('Acme', 'acme', 'acme.com', '{now}', '{now}')",
            f"INSERT INTO company (name, name_key, created_at, updated_at) "
            f"VALUES ('Beta', 'beta', '{now}', '{now}')",
            f"INSERT INTO proposal (kind, title, status, created_at, updated_at) "
            f"VALUES ('source', 'Old', 'dismissed', '{now}', '{now}')",
            f"INSERT INTO source (kind, name, url, status, created_at, updated_at) "
            f"VALUES ('greenhouse', 'A', 'https://example.com/a', 'proposed', '{now}', '{now}')",
        ):
            connection.exec_driver_sql(sql)
    migrate(db)
    with session_factory(db)() as session:
        by_name = {c.name: c for c in session.query(Company)}
        assert by_name["Acme"].domains == ["acme.com"]
        assert by_name["Beta"].domains == []
        assert session.query(Proposal).one().status == "rejected"
        assert session.query(Source).one().health == "unknown"


def test_downgrade_restores_the_first_revision(tmp_path: Path) -> None:
    db = open_engine(tmp_path / "back.db", new_database_key())
    migrate(db)
    with session_factory(db)() as session:
        session.add(Company(name="Acme", name_key="acme", domains=["acme.com", "x.com"]))
        session.add(Proposal(kind="source", title="A", status="rejected"))
        session.commit()
    _run(db, "downgrade", FIRST_REVISION)
    with db.connect() as connection:
        assert connection.exec_driver_sql("SELECT domain FROM company").scalar() == "acme.com"
        assert connection.exec_driver_sql("SELECT status FROM proposal").scalar() == "dismissed"


def _job_with_children(session: Session, payload: dict[str, object]) -> None:
    """Add a job and an assessment that uses it, as they were at migration `d196a0de0001`."""
    session.add(Company(name="Acme", name_key="acme"))
    source = Source(kind="lever", name="s", url="u", status="approved")
    session.add(source)
    session.flush()
    session.execute(
        insert(Job).values(
            company_id=1, source_id=source.id, external_id="1", title="T", url="u",
            raw_payload=payload, dedupe_key="k", first_seen_at=utcnow(), last_seen_at=utcnow(),
        )
    )  # fmt: skip
    session.add(Assessment(job_id=1, filter_passed=True))
    session.commit()


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"first_published": "2026-10-01T09:00:00-04:00"}, date(2026, 10, 1)),
        ({"createdAt": 1_790_000_000_000}, date(2026, 9, 21)),
        ({"publishedAt": "soon", "updated_at": "2026-10-02"}, date(2026, 10, 2)),
        ({"first_published": "2999-01-01"}, None),
        ({}, None),
    ],
)
def test_the_posting_date_is_filled_in_and_can_be_undone_with_real_rows(
    tmp_path: Path, payload: dict[str, object], expected: date | None
) -> None:
    """CH-236: stored jobs kept no posting date, and the downgrade broke on a job in use."""
    engine = open_engine(tmp_path / "old.db", new_database_key())
    _run(engine, "upgrade", "d196a0de0001")
    with session_factory(engine)() as session:
        _job_with_children(session, payload)
    migrate(engine)
    with session_factory(engine)() as session:
        assert session.scalars(select(Job.posted_on)).one() == expected
    _run(engine, "downgrade", "d196a0de0001")
    assert "posted_on" not in {c["name"] for c in inspect(engine).get_columns("job")}
    with session_factory(engine)() as session:
        assert session.scalar(select(func.count()).select_from(Assessment)) == 1


def test_run_problems_can_be_undone_when_other_rows_point_at_the_run(tmp_path: Path) -> None:
    """CH-238: the downgrade rebuilt `run_log` and broke on a run with logged model calls."""
    engine = open_engine(tmp_path / "runs.db", new_database_key())
    migrate(engine)
    with session_factory(engine)() as session:
        run = RunLog(step="nightly", started_at=utcnow())
        session.add(run)
        session.flush()
        session.add(LLMUsage(run_id=run.id, provider="p", model="m", input_tokens=1,
                             output_tokens=1, cost_usd=0.0))  # fmt: skip
        session.commit()
    _run(engine, "downgrade", "8b4ad1735738")
    assert "problems" not in {c["name"] for c in inspect(engine).get_columns("run_log")}
