"""What a review of the runs, imports and plan found (CH-315). Made-up data, no network."""

from __future__ import annotations

import re
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.catchup import decide, record_skip
from careerhub.core.migrate import _config, migrate
from careerhub.core.models import Job, Person, RunLog, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.settings import Settings
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import NormalizedJob, ingest, store_jobs
from careerhub.modules.jobs.manual import ManualJobError, add_job
from careerhub.modules.jobs.store import only_visible_copies
from careerhub.modules.network import import_alumni
from careerhub.modules.plan.freebusy import Interval
from careerhub.modules.plan.weekly import PlanTask, plan_week

NY = ZoneInfo("America/New_York")
START = datetime(2026, 12, 10, 7, tzinfo=UTC)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def board(session: Session, kind: str = "greenhouse") -> Source:
    source = Source(kind=kind, name=kind, url=f"https://{kind}.example", status="approved")
    session.add(source)
    session.flush()
    return source


def posting(number: int, place: str = "Boston, MA", title: str | None = None) -> NormalizedJob:
    return NormalizedJob("Acme", str(number), title or f"Role {number}", f"u{number}", place, "T")


def visit(session: Session, source: Source, numbers: range, day: int, partial: bool = True) -> int:
    """Fetch these postings on this day after the start; return how many jobs it closed."""
    now = START + timedelta(days=day)
    report = store_jobs(session, source, [posting(n) for n in numbers], now=now, partial=partial)
    source.last_fetched_at = now
    session.commit()
    return report.closed


def test_a_cut_off_listing_after_a_long_break_closes_nothing(session: Session) -> None:
    source = board(session)
    visit(session, source, range(20), 0, partial=False)
    assert visit(session, source, range(5), 15) == 0
    assert visit(session, source, range(5), 20) == 0
    assert visit(session, source, range(5), 28) == 0
    assert visit(session, source, range(5), 29) == 15  # looked for 14 days since the break


def test_without_a_break_a_missing_job_still_closes_after_14_days(session: Session) -> None:
    source = board(session)
    visit(session, source, range(20), 0, partial=False)
    assert [visit(session, source, range(5), day) for day in (7, 13, 14)] == [0, 0, 15]


def test_two_runs_in_one_evening_and_night_are_one_day(session: Session) -> None:
    source = board(session)
    visit(session, source, range(3), 0, partial=False)
    closed = []
    for moment in ("2026-12-26T07:00", "2026-12-27T01:00", "2026-12-27T07:00", "2026-12-28T01:00"):
        now = datetime.fromisoformat(moment).replace(tzinfo=UTC)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(ingest, "utcnow", lambda now=now: now)
            try:
                ingest.ingest_source(session, source, lambda *_: [], "Acme", retries=0)
                closed.append(moment)
            except ingest.FetchError:
                pass
    assert closed == []  # two days in New York, though three in UTC


def test_a_job_due_today_is_planned_beside_the_ones_you_chose() -> None:
    now = datetime(2026, 12, 26, 14, tzinfo=UTC)  # Saturday, 9:00 a.m. in New York
    free = [Interval(now + timedelta(days=d), now + timedelta(days=d, hours=8)) for d in range(3)]
    today = datetime(2026, 12, 27, 4, 59, tzinfo=UTC)
    tasks = [
        PlanTask("ranked, due today", 90, 70, today),
        PlanTask("chosen, due later", 90, 0, today + timedelta(days=35), chosen=True),
        PlanTask("chosen, no deadline", 90, 0, None, chosen=True),
    ]
    plan = plan_week(tasks, free, 360, NY)
    assert [b.task.title for b in plan.blocks] == [t.title for t in tasks] and not plan.unplaced
    # With room for two only, the chosen ones get it.
    plan = plan_week(tasks, free, 180, NY, daily_share=1.0)
    assert [b.task.title for b in plan.blocks] == [t.title for t in tasks[1:]]


def test_a_ranked_job_never_takes_the_place_of_a_chosen_one() -> None:
    now = datetime(2026, 12, 26, 14, tzinfo=UTC)
    free = [Interval(now, now + timedelta(minutes=90))]
    tasks = [
        PlanTask("ranked", 90, 70, now + timedelta(hours=2)),
        PlanTask("chosen", 90, 0, None, chosen=True),
    ]
    plan = plan_week(tasks, free, 360, NY)
    assert [b.task.title for b in plan.blocks] == ["chosen"]


def test_an_excel_list_with_a_wrong_size_is_read_whole(session: Session, tmp_path: Path) -> None:
    import openpyxl

    book = openpyxl.Workbook()
    assert book.active is not None
    for row in (("Name", "Company"), ("Ada Sample", "Acme"), ("Ben Example", "Acme")):
        book.active.append(row)
    book.save(tmp_path / "right.xlsx")
    with (
        zipfile.ZipFile(tmp_path / "right.xlsx") as right,
        zipfile.ZipFile(tmp_path / "wrong.xlsx", "w") as wrong,
    ):
        for name in right.namelist():
            data = right.read(name)
            if name.endswith("sheet1.xml"):
                data, count = re.subn(rb'<dimension ref="[^"]*"', b'<dimension ref="A1"', data)
                assert count == 1
            wrong.writestr(name, data)
    assert import_alumni(session, tmp_path / "wrong.xlsx", "Tufts").created == 2
    assert len(session.scalars(select(Person)).all()) == 2


def test_a_pasted_job_is_matched_by_its_city(session: Session) -> None:
    source = board(session)
    places = ("Dublin, Ireland", "Boston, MA")
    store_jobs(session, source, [posting(n, p, "Engineer") for n, p in enumerate(places)])
    link = "https://www.linkedin.com/jobs/view/{}"
    found = add_job(session, link.format(1), "Acme", "Engineer", "Boston, MA. Build things.")
    assert found.listed and found.job.location == "Boston, MA"
    other = add_job(session, link.format(2), "Acme", "Engineer", "Austin, TX. Build things.")
    assert not other.listed and other.job.raw_text == "Austin, TX. Build things."
    with pytest.raises(ManualJobError, match=r"several open jobs.*Boston, MA; Dublin, Ireland"):
        add_job(session, link.format(3), "Acme", "Engineer")


def nightly(session: Session, hour: int, status: str) -> None:
    started = datetime(2026, 12, 26, hour, tzinfo=NY).astimezone(UTC)
    session.add(RunLog(step="nightly", status=status, started_at=started))
    session.commit()


def test_a_cut_off_catch_up_is_tried_once_more(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "careerhub.catchup._closes", lambda *_: datetime(2026, 12, 26, 8, tzinfo=NY)
    )
    now = datetime(2026, 12, 26, 6, tzinfo=NY)
    record_skip(session, datetime(2026, 12, 26, 2, tzinfo=NY).astimezone(UTC))
    nightly(session, 3, "running")
    assert decide(session, now, "ac", Settings()).run
    nightly(session, 4, "running")
    assert "cut off twice" in decide(session, now, "ac", Settings()).reason
    nightly(session, 5, "failed")
    assert "already happened" in decide(session, now, "ac", Settings()).reason


def test_an_upgrade_links_a_job_posted_again(session: Session) -> None:
    """A closed posting and a new one at one source are the same opening."""
    first, search = board(session), board(session, "themuse")
    store_jobs(session, first, [posting(1, title="Engineer")], now=START)
    store_jobs(session, first, [posting(2, title="Engineer")], now=START + timedelta(days=1))
    store_jobs(session, search, [posting(3, title="Engineer")], partial=True)
    for job in session.scalars(select(Job)):
        job.duplicate_of_id = None
    session.commit()
    engine = session.get_bind()
    config = _config()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "c280a0de0001")
    migrate(engine)  # type: ignore[arg-type]
    session.expire_all()
    shown = session.scalars(only_visible_copies(select(Job)).where(Job.status != "closed")).all()
    assert [job.external_id for job in shown] == ["2"]


@pytest.mark.parametrize("days", [range(0, 60, 9), range(0, 60, 14), (0, 6, 15, 21, 30, 36)])
def test_an_ended_job_closes_in_the_end_with_rare_runs(session: Session, days: range) -> None:
    source = board(session, "themuse")
    visit(session, source, range(6), 0)
    assert sum(visit(session, source, range(5), day) for day in days if day) == 1


def test_a_ranked_job_never_costs_a_chosen_one_its_deadline() -> None:
    saturday = datetime(2026, 12, 26, 15, tzinfo=UTC)

    def gap(day: int, hour: float, hours: float) -> Interval:
        start = saturday + timedelta(days=day, hours=hour)
        return Interval(start, start + timedelta(hours=hours))

    free = [gap(0, 0, 1.5), gap(2, 0, 2), gap(5, 4, 1.5), gap(6, -1, 3)]

    def due(day: int) -> datetime:
        return datetime(2026, 12, 27, 4, 59, tzinfo=UTC) + timedelta(days=day)

    chosen = [PlanTask(f"chosen {n}", 90, 0, due(n), chosen=True) for n in (2, 3, 5, 30)]
    ranked = [
        PlanTask("message", 30, 81, due(1), "outreach"),
        PlanTask("ranked", 90, 80, due(2)),
        PlanTask("ranked, open", 90, 70),
    ]
    planned = {b.task.title for b in plan_week([*chosen, *ranked], free, 300, NY).blocks}
    assert {"chosen 2", "chosen 3", "chosen 5"} <= planned


def test_one_job_at_two_sources_is_still_known(session: Session) -> None:
    first, search = board(session), board(session, "themuse")
    store_jobs(session, first, [posting(1, "Boston, MA; New York, NY", "Engineer")])
    store_jobs(session, search, [posting(2, "Boston, MA", "Engineer")], partial=True)
    link = "https://www.linkedin.com/jobs/view/{}"
    for number, text in enumerate((None, "Engineer at Acme. Boston, MA. Build things.")):
        found = add_job(session, link.format(number), "Acme", "Engineer", text)
        assert found.listed and found.job.external_id == "1"


@pytest.mark.parametrize(
    ("text", "city"),
    [
        ("Austin, TX. Our HQ is in Boston.", "Austin, TX"),
        ("Denver, CO. Our HQ is in Austin.", None),
        ("Boston Labs. Austin, TX.", "Austin, TX"),
        ("Boston Labs. Denver, CO.", None),
    ],
)
def test_the_city_named_first_decides(session: Session, text: str, city: str | None) -> None:
    source = board(session)
    jobs = [
        NormalizedJob("Boston Labs", place, "Engineer", f"https://e.com/{place[:2]}", place, "T")
        for place in ("Boston, MA", "Austin, TX")
    ]
    store_jobs(session, source, jobs)
    found = add_job(session, "https://x.com/jobs/1", "Boston Labs", "Engineer", text)
    assert found.listed is (city is not None) and found.job.location == city
    # The job's own link always finds it.
    own = add_job(session, "https://e.com/Au", "Boston Labs", "Engineer")
    assert own.listed and own.job.location == "Austin, TX"


@pytest.mark.parametrize("days", [(20, *range(21, 30), 47), (20, 41)])
def test_a_second_long_break_closes_nothing_either(session: Session, days: tuple[int]) -> None:
    source = board(session, "themuse")
    visit(session, source, range(6), 0)
    assert sum(visit(session, source, range(5), day) for day in days) == 0


@pytest.mark.parametrize(
    ("listed", "pasted"),
    [
        ("Saint Louis, MO", "St. Louis, MO"),
        ("Montreal, QC", "Montr\u00e9al, QC"),
        ("Winston-Salem, NC", "Winston Salem, NC"),
        ("San Francisco, CA", "San\u00a0Francisco, CA"),
    ],
)
def test_a_city_spelled_another_way_is_the_same(session: Session, listed: str, pasted: str) -> None:
    source = board(session)
    store_jobs(session, source, [posting(1, "Boston, MA", "E"), posting(2, listed, "E")])
    found = add_job(session, "https://x.com/jobs/1", "Acme", "E", f"{pasted}. Build things.")
    assert found.listed and found.job.location == listed
