"""What a last look at a whole night of changes found (CH-388). Everything is invented."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Company, Job, Source, utcnow
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.extract import repair_deadline
from careerhub.web.today import gather_today


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def fill(session: Session, jobs: int, due: int) -> None:
    now = utcnow()
    day = (now + timedelta(days=3)).date().isoformat()
    source = Source(kind="greenhouse", name="s", url="u", status="approved")
    firms = [Company(name=f"Firm {n}", name_key=f"firm {n}") for n in range(40)]
    session.add_all([source, *firms])
    session.flush()
    rows = [
        Job(
            company_id=firms[n % 40].id,
            source_id=source.id,
            external_id=str(n),
            title=f"Role {n}",
            url="u",
            location="Boston, MA",
            raw_text="t",
            first_seen_at=now,
            last_seen_at=now,
            dedupe_key=f"k{n}",
            structured_fields={"fields": {"deadline": day if n < due else None}},
        )
        for n in range(jobs)
    ]
    session.add_all(rows)
    session.flush()
    session.add_all(Assessment(job_id=j.id, filter_passed=True, fit_score=50.0) for j in rows[:due])
    session.commit()


def test_today_asks_the_same_however_many_deadlines(session: Session) -> None:
    fill(session, 200, 30)
    asked: list[str] = []
    event.listen(session.get_bind(), "before_cursor_execute", lambda *a: asked.append(str(a[2])))
    view = gather_today(session, utcnow())
    same_job = sum("job.dedupe_key, job.duplicate_of_id" in " ".join(q.split()) for q in asked)
    assert len(view.deadlines) == 30 and same_job < 20


@pytest.mark.parametrize(
    "said", ["12 / 15 / 2026", "Dec15, 2026", "15. Dez. 2026", "Mitte Dezember"]
)
def test_a_stated_deadline_that_passed_stays(session: Session, said: str) -> None:
    fill(session, 1, 1)
    job = session.query(Job).one()
    job.raw_text = f"Build robots. Applications are due {said}."
    job.structured_fields = {"fields": {"deadline": "2026-12-15"}, "deadline_checked": True}
    repair_deadline(session, job)
    assert job.structured_fields["fields"]["deadline"] == "2026-12-15"


@pytest.mark.parametrize("said", ["We set out 15 goals", "Our decade of decisions", "Team of 12"])
def test_an_invented_one_still_goes(session: Session, said: str) -> None:
    fill(session, 1, 1)
    job = session.query(Job).one()
    job.raw_text = said
    job.structured_fields = {"fields": {"deadline": "2026-09-15"}, "deadline_checked": True}
    repair_deadline(session, job)
    assert job.structured_fields["fields"]["deadline"] is None
