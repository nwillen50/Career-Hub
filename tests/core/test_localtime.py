"""Days are the user's days, not UTC's (CH-257)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.core.localtime import user_day
from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.settings import Settings, save_settings
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.applications import track, tracker_rows
from careerhub.web.job_detail import gather_job

#: 8:30 p.m. on Dec 27 in New York, already Dec 28 in UTC.
EVENING = datetime(2026, 12, 28, 1, 30, tzinfo=UTC)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def test_the_evening_still_belongs_to_the_users_day(session: Session) -> None:
    assert user_day(EVENING) == date(2026, 12, 27)
    save_settings(Settings(timezone="Asia/Tokyo"))
    assert user_day(EVENING) == date(2026, 12, 28)


def test_the_tracker_and_job_detail_use_the_users_day(session: Session) -> None:
    source = Source(kind="lever", name="s", url="u")
    company = Company(name="Acme", name_key="acme")
    session.add_all([source, company])
    session.flush()
    for day in ("2026-12-26", "2026-12-27", "2027-01-03", "2027-01-04"):
        job = Job(
            company_id=company.id, source_id=source.id, external_id=day, title=day, url="u",
            dedupe_key=day, first_seen_at=EVENING, last_seen_at=EVENING,
            structured_fields={"fields": {"deadline": day}},
        )  # fmt: skip
        session.add(job)
        session.flush()
        track(session, job.id, "interested", EVENING)
    rows = tracker_rows(session, "deadlines_week", now=EVENING)
    assert [row.title for row in rows] == ["2026-12-27", "2027-01-03"]
    detail = gather_job(session, rows[0].job_id)
    assert detail is not None and detail.first_seen == date(2026, 12, 27)
