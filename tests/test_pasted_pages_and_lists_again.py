"""Pasted pages and alumni lists as students have them (CH-386). Invented people."""

from __future__ import annotations

import time
import zipfile
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Job, Person
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.core.textfile import decode_text
from careerhub.modules.jobs import extract as job_extract
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import apply_filters
from careerhub.modules.jobs.manual import add_job
from careerhub.modules.network.alumni import import_alumni
from careerhub.modules.network.layouts import read_table
from careerhub.profile.documents import read_document
from careerhub.profile.extract import build_request
from careerhub.profile.files import ProfileFileError
from careerhub.profile.linkedin import import_connections
from careerhub.profile.models import HardConstraints, ProfileDoc

NAME = "Maya Lindqvist"


@pytest.fixture
def session(tmp_path: Path) -> Session:
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def pdf(path: Path, texts: list[tuple[int, int, str]]) -> Path:
    """Write a one-page PDF that draws each (x, y, text) in the order given."""
    parts = [f"BT /F1 9 Tf {x} {y} Td ({t}) Tj ET" for x, y, t in texts]
    stream = "\n".join(parts).encode("cp1252")
    bodies = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(bodies, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    end = b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % len(out)
    path.write_bytes(out + b"xref\n0 6\n0000000000 65535 f \n" + table + end)
    return path


def sent(kind: str, path: Path, name: str = NAME) -> str:
    prompt = build_request(kind, read_document(path).text, ProfileDoc(name=name)).prompt  # type: ignore[arg-type]
    return prompt.split("=== DOCUMENT START ===")[1].split("=== DOCUMENT END")[0]


TOP = (
    "Analyst\nLondon, England\n\u00a380,000 - \u00a388,000 a year\nAbout the job\n"
    "We build sensors.\n"
)
MORE = "More jobs\nSenior ML Engineer\nInitech\nSan Francisco, CA (On-site)\n$210K/yr - $260K/yr\n"


def paste(session: Session, text: str) -> Job:
    return add_job(session, "https://www.linkedin.com/jobs/view/1", "Globex", "Analyst", text).job


def test_another_jobs_pay_does_not_hide_the_pasted_one(session: Session) -> None:
    fields = JobFields(salary_min_usd=80000, salary_max_usd=88000, locations=["London, England"])
    wanted = HardConstraints(min_salary_usd=90000)
    other = "More jobs\nSupport Analyst\nInitech\nBoston, MA\n$60K/yr - $70K/yr\n"
    assert apply_filters(paste(session, TOP), fields, wanted).passed
    session.query(Job).delete()
    result = apply_filters(paste(session, TOP + other), fields, wanted)
    assert result.passed, result.reasons


def test_a_long_page_keeps_its_own_pay_not_the_next_jobs(session: Session) -> None:
    duties = "Duties include calibration of sensor arrays. " * 290
    page = f"Analyst\nBoston, MA\nAbout the job\n{duties}\nThe pay is $120,000 to $145,000.\n"
    page += "Set alert for similar jobs\nAbout the company\nGlobex, 10,001+ employees\n"
    page += MORE + "Staff Data Scientist\nHooli\nRemote\n" + "Show more jobs like this\n" * 6
    prompt = job_extract.build_request(paste(session, page), "Globex").prompt
    assert "$210K" not in prompt or "$120,000" in prompt, prompt[-500:]


def test_an_alumni_csv_from_an_older_excel_for_mac_keeps_its_accents(
    tmp_path: Path, session: Session
) -> None:
    export = "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
    export += (
        "Jos\u00e9,P\u00e9rez,https://www.linkedin.com/in/jp1,,Nestl\u00e9,Analyst,12 Dec 2026\n"
    )
    (tmp_path / "Connections.csv").write_text(export, encoding="utf-8")
    import_connections(session, tmp_path / "Connections.csv")
    rows = "Name;Company;Title\rJos\u00e9 P\u00e9rez;Nestl\u00e9;Analyst\r"
    (tmp_path / "alumni.csv").write_bytes(rows.encode("mac_roman"))
    import_alumni(session, tmp_path / "alumni.csv", "Tufts")
    people = [(p.full_name, p.company.name) for p in session.scalars(select(Person)) if p.company]
    assert people == [("Jos\u00e9 P\u00e9rez", "Nestl\u00e9")]


def test_people_under_one_merged_company_cell_are_imported(
    tmp_path: Path, session: Session
) -> None:
    book = openpyxl.Workbook()
    sheet = book.active
    for row in (["Company", "Name"], ["Globex", "Ana Ruiz"], [None, "Bo Chen"]):
        sheet.append(row)
    sheet.merge_cells("A2:A3")
    book.save(tmp_path / "a.xlsx")
    assert import_alumni(session, tmp_path / "a.xlsx", "Tufts").created == 2


def test_a_summary_sheet_first_says_to_choose_a_sheet(tmp_path: Path, session: Session) -> None:
    book = openpyxl.Workbook()
    book.active.append(["Company", "Count"])
    book.active.append(["Globex", 3])
    book.create_sheet("Alumni").append(["Name", "Company"])
    book.save(tmp_path / "a.xlsx")
    with pytest.raises(ProfileFileError, match="--sheet"):
        import_alumni(session, tmp_path / "a.xlsx", "Tufts")


def test_a_repeated_header_and_a_total_are_not_people(tmp_path: Path, session: Session) -> None:
    rows = "Name,Title,Company\nAna Ruiz,SWE,Globex\nName,Title,Company\nCy Diaz,DS,Initech\n"
    (tmp_path / "a.csv").write_text(rows, encoding="utf-8")
    import_alumni(session, tmp_path / "a.csv", "Tufts")
    assert "Name" not in session.scalars(select(Person.full_name)).all()


def test_the_cut_waits_for_the_jobs_own_text(session: Session) -> None:
    """A page that lists other jobs first keeps its description."""
    page = "Analyst\nGlobex\nSimilar jobs\nBroker\nAbout the job\nWe build sensors.\n"
    assert "We build sensors." in str(paste(session, page).raw_text)
    session.query(Job).delete()
    page = "More jobs\nBroker\nAnalyst\nAbout the job\nYou will review similar jobs.\nPay: $90,000"
    assert "Pay: $90,000" in str(paste(session, page).raw_text)


def test_windows_and_utf8_files_read_as_before() -> None:
    assert decode_text("Jos\u00e9;Nestl\u00e9\r\n".encode("cp1252")) == "Jos\u00e9;Nestl\u00e9\r\n"
    assert decode_text("Jos\u00e9;Nestl\u00e9\r".encode()) == "Jos\u00e9;Nestl\u00e9\r"


def test_a_merged_title_adds_nobody(tmp_path: Path, session: Session) -> None:
    book = openpyxl.Workbook()
    sheet = book.active
    for row in (["Alumni of 2020", None], ["Name", "Company"], ["Ana Ruiz", "Globex"]):
        sheet.append(row)
    sheet.merge_cells("A1:B1")
    sheet.merge_cells("B3:B6")
    book.save(tmp_path / "a.xlsx")
    report = import_alumni(session, tmp_path / "a.xlsx", "Tufts")
    assert (report.created, report.skipped) == (1, 0)


def book(path: Path, rows: list[list[Any]], merges: list[str]) -> Path:
    workbook = openpyxl.Workbook()
    for row in rows:
        workbook.active.append(row)
    for block in merges:
        workbook.active.merge_cells(block)
    workbook.save(path)
    return path


@pytest.mark.parametrize(
    "heading",
    ["Full job description", "Job Summary", "Overview", "The Role", "What you will do"],
)
def test_description_after_the_sidebar_is_kept(session: Session, heading: str) -> None:
    page = (
        "Data Analyst\nAcme\nBoston, MA\nSimilar jobs\nData Engineer\nZed\n"
        f"{heading}\nYou will write SQL all day."
    )
    url = "https://jobs.example.com/1"
    result = add_job(session, url, company="Acme", title="Data Analyst", text=page)
    assert "SQL" in result.job.raw_text


def test_two_row_header_adds_nobody_called_name(session: Session, tmp_path: Path) -> None:
    rows = [["Name", "Company", "Contact info", None], [None, None, "Email", "Phone"]]
    rows.append(["Ada Moss", "Acme", "a@x.org", "1"])
    import_alumni(session, book(tmp_path / "a.xlsx", rows, ["A1:A2", "B1:B2", "C1:D1"]), "Club")
    assert [p.full_name for p in session.scalars(select(Person))] == ["Ada Moss"]


def test_person_merged_over_two_emails_is_one_person(session: Session, tmp_path: Path) -> None:
    rows = [["Name", "Company", "Email"], ["Ada Moss", "Acme", "a@x.org"]]
    rows.append([None, None, "ada@home.org"])
    import_alumni(session, book(tmp_path / "a.xlsx", rows, ["A2:A3", "B2:B3"]), "Club")
    assert [p.full_name for p in session.scalars(select(Person))] == ["Ada Moss"]


def test_merge_over_a_whole_column_is_quick(tmp_path: Path) -> None:
    made = book(tmp_path / "a.xlsx", [["Name", "Company"], ["Ada Moss", "Acme"]], [])
    wide = tmp_path / "b.xlsx"
    block = b'</sheetData><mergeCells><mergeCell ref="A5:A1048576"/></mergeCells>'
    with zipfile.ZipFile(made) as old, zipfile.ZipFile(wide, "w") as new:
        for name in old.namelist():
            new.writestr(name, old.read(name).replace(b"</sheetData>", block))
    start = time.monotonic()
    read_table(wide)
    assert time.monotonic() - start < 2


def test_a_link_above_or_a_match_list_cuts_nothing(session: Session) -> None:
    page = "Analyst\nOther jobs at Globex\nQualifications match\nSQL\nRelated jobs\nBroker\n"
    page += "Join us\nWe build sensors for ships and for trains.\n"
    assert "for ships" in str(paste(session, page).raw_text)
