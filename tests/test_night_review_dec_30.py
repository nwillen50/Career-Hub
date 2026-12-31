"""Faults found by the independent reviews of Dec 30 (CH-344). Made-up data."""

from __future__ import annotations

import csv
import io
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import openpyxl
import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.applications import set_follow_up, track
from careerhub.modules.network import layouts
from careerhub.modules.network.schools import same_school
from careerhub.modules.plan.freebusy import Interval
from careerhub.modules.plan.kept import keep_plan, minutes_done_this_week
from careerhub.modules.plan.weekly import PlannedBlock, PlanTask, WeekPlan, plan_week
from careerhub.profile.files import ProfileFileError, load_profile_doc
from careerhub.web.tracker_view import clean_query, csv_for, gather_tracker

NOW = datetime(2026, 12, 30, 14, 0, tzinfo=UTC)  # 9 a.m. in New York


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    db = session_factory(engine)()
    db.add(Source(kind="greenhouse", name="s", url="u", status="approved"))
    db.commit()
    return db


def add_job(session: Session, company: str) -> Job:
    row = Job(
        company=Company(name=company, name_key=company.lower()), source_id=1, external_id=company,
        title="Engineer", url="u", dedupe_key=company, first_seen_at=NOW, last_seen_at=NOW,
        )  # fmt: skip
    session.add(row)
    session.commit()
    return row


PROFILE = "---\nname: Ana Lee\nskills: [python]\n---\nAbout me.\n"


@pytest.mark.parametrize("start", ["\ufeff", "\n", "\ufeff\n\n"])
def test_a_profile_saved_with_an_invisible_mark_or_an_empty_line_is_read(
    tmp_path: Path, start: str
) -> None:
    path = tmp_path / "profile.md"
    path.write_text(start + PROFILE, encoding="utf-8")
    doc = load_profile_doc(path)
    assert doc is not None
    assert (doc.name, doc.about) == ("Ana Lee", "About me.")


def test_a_small_excel_file_that_unpacks_to_gigabytes_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "alumni.xlsx"
    workbook = openpyxl.Workbook()
    workbook.active.append(["Name", "Company"])
    workbook.active.append(["Ana Lee", "Acme"])
    workbook.save(path)
    assert layouts.read_table(path).rows == [["Ana Lee", "Acme"]]
    monkeypatch.setattr(layouts, "MAX_UNPACKED", 1024 * 1024)
    with zipfile.ZipFile(path, "a", zipfile.ZIP_DEFLATED) as packed:
        packed.writestr("xl/worksheets/sheet2.xml", "A" * (2 * 1024 * 1024))
    with pytest.raises(ProfileFileError, match="too large once opened"):
        layouts.read_table(path)


def test_an_urgent_job_left_out_by_the_daily_share_says_so() -> None:
    zone = ZoneInfo("America/New_York")
    due = datetime(2026, 12, 31, 23, 59, tzinfo=zone).astimezone(UTC)
    tasks = [PlanTask(f"Apply {n}", 90, 80 - n, due=due, job_id=n) for n in range(3)]
    free = [Interval(NOW + timedelta(days=n), NOW + timedelta(days=n, hours=12)) for n in range(4)]
    plan = plan_week(tasks, free, 300, zone)
    assert len(plan.blocks) == 2
    assert [u.reason for u in plan.unplaced] == [
        "the free time left is on days that already have enough planned"
    ]


def test_the_csv_is_in_the_order_the_page_shows(session: Session) -> None:
    for company, days in (("Zeta", 9), ("Acme", 5), ("Mid", 7)):
        made = track(session, add_job(session, company).id, "interested", NOW)
        set_follow_up(session, made.id, NOW + timedelta(days=days))
    for sort, direction in ((None, None), ("follow_up", "asc"), ("follow_up", "desc")):
        query = clean_query(None, None, [], sort, direction)
        page = [row.company for row in gather_tracker(session, query, NOW)]
        rows = list(csv.reader(io.StringIO(csv_for(session, query, NOW))))
        assert [row[0] for row in rows[1:]] == page
    assert page == ["Zeta", "Mid", "Acme"]


def test_a_block_the_tracker_finished_counts_before_a_new_plan_is_made(session: Session) -> None:
    job = add_job(session, "Acme")
    task = PlanTask("Apply", 90, 80, job_id=job.id)
    block = PlannedBlock(task, NOW, NOW + timedelta(minutes=90))
    keep_plan(session, WeekPlan(300, blocks=[block]), NOW)
    assert minutes_done_this_week(session, NOW) == 0
    track(session, job.id, "applied", NOW)
    assert minutes_done_this_week(session, NOW) == 90


@pytest.mark.parametrize(
    ("theirs", "mine"),
    [
        ("Universite de Montreal", "Universit\u00e9 de Montr\u00e9al"),
        ("Universite\u0301 de Montre\u0301al", "Universit\u00e9 de Montr\u00e9al"),
        ("NYU Stern", "New York University"),
        ("MIT Sloan", "Massachusetts Institute of Technology"),
    ],
)
def test_one_school_written_two_ways_is_one(theirs: str, mine: str) -> None:
    assert same_school([theirs], [mine]) == theirs


@pytest.mark.parametrize("mark", [";", "|"])
def test_a_list_with_its_own_separator_inside_quotes_is_read(tmp_path: Path, mark: str) -> None:
    path = tmp_path / "alumni.csv"
    path.write_text(f'Name{mark}Company\nLi M\u00fcller{mark}"Beta{mark} Co"\n', encoding="utf-8")
    assert layouts.read_table(path).rows == [["Li M\u00fcller", f"Beta{mark} Co"]]


def test_a_title_line_that_names_columns_does_not_decide_the_separator(tmp_path: Path) -> None:
    path = tmp_path / "alumni.csv"
    path.write_text(
        "Columns: name; company; title; email\n"
        'Full Name,Employer,Phone\nAna Lee,"Acme, Inc.",555\n',
        encoding="utf-8",
    )
    assert layouts.read_table(path).rows == [["Ana Lee", "Acme, Inc.", "555"]]
