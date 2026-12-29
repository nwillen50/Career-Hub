"""Resumes and transcripts as students really keep them (CH-336). Made-up data."""

from __future__ import annotations

from pathlib import Path

import docx
import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import Router
from careerhub.llm.fake import FakeProvider
from careerhub.llm.validated import ValidationFailed
from careerhub.profile.documents import latex_to_text, read_document
from careerhub.profile.extract import build_request, extract_and_save, file_sha256
from careerhub.profile.inputs import find_resume
from careerhub.profile.models import ProfileDoc
from careerhub.profile.readiness import missing_items
from careerhub.web.profile_view import gather_profile


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_a_latex_resume_in_several_files_is_read_or_reported(tmp_path: Path) -> None:
    (tmp_path / "sections").mkdir()
    write(tmp_path / "sections" / "experience.tex", r"\cventry{Robotics intern}{Acme}{2026}")
    main = write(
        tmp_path / "main.tex",
        "\\documentclass{awesome-cv}\n\\begin{document}\nJane Sample\n"
        "\\input{sections/experience}\n\\end{document}\n",
    )
    document = read_document(main)
    assert "Robotics intern" in document.text or document.problems


def test_a_word_table_stays_under_its_heading(tmp_path: Path) -> None:
    document = docx.Document()
    for term, course in (("Fall 2025", "Algorithms"), ("Spring 2026", "Databases")):
        document.add_paragraph(term)
        table = document.add_table(1, 2)
        table.cell(0, 0).text, table.cell(0, 1).text = course, "A"
    document.save(tmp_path / "transcript.docx")
    text = read_document(tmp_path / "transcript.docx").text
    assert text.splitlines() == ["Fall 2025", "Algorithms | A", "Spring 2026", "Databases | A"]


def test_words_lock_file_is_not_a_second_resume(tmp_path: Path) -> None:
    docx.Document().save(tmp_path / "Jane_Sample.docx")
    (tmp_path / "~$ne_Sample.docx").write_bytes(b"\x04Jane" + b"\0" * 157)
    found, _ = find_resume(tmp_path)
    assert found is not None and found.main.name == "Jane_Sample.docx"


@pytest.mark.parametrize(
    ("names", "word"),
    [(["cv 2026.pdf", "cv 2027.pdf"], "everal"), (["cv.pages"], "PDF from Pages")],
)
def test_the_checklist_says_why_no_resume_was_found(
    session: Session, tmp_path: Path, names: list[str], word: str
) -> None:
    folder = tmp_path / "inputs" / "resume"
    folder.mkdir(parents=True)
    for name in names:
        (folder / name).write_bytes(b"PK")
    (tmp_path / "profile").mkdir()
    write(tmp_path / "profile" / "profile.md", "---\nname: Jane Sample\n---\n")
    (line,) = [item for item in missing_items(session) if item.startswith("Resume")]
    assert word in line


@pytest.mark.parametrize(
    "off", ["\\begin{comment}\nBarista\n\\end{comment}", "\\iffalse\nBarista\n\\fi"]
)
def test_latex_that_is_switched_off_is_not_read(off: str) -> None:
    text = latex_to_text(f"\\begin{{document}}\nEngineer\n{off}\nTutor\n\\end{{document}}")
    assert text.splitlines() == ["Engineer", "Tutor"]


def test_the_end_of_a_long_transcript_is_sent() -> None:
    legend = "Grading key: A is excellent work, and credits are semester hours.\n" * 190
    text = f"{legend}Fall 2026\nMachine Learning A\nCumulative GPA 3.81\n"
    request = build_request("transcript", text, ProfileDoc(name="Jane Sample"))
    assert "Cumulative GPA 3.81" in request.prompt


def test_an_answer_inside_a_wrapper_is_not_saved_as_nothing_found(
    session: Session, tmp_path: Path
) -> None:
    wrapped = '{"facts": {"skills": ["Python", "SQL"]}}'
    router = Router([FakeProvider("m", replies=[wrapped, '{"skills": ["Python", "SQL"]}'])])
    resume = write(tmp_path / "resume.txt", "Skills: Python, SQL")
    row = extract_and_save(session, router, "resume", resume, ProfileDoc(name="Jane Sample"), ["m"])
    assert row is not None and row.facts["skills"] == ["Python", "SQL"]


def test_the_profile_page_says_why_a_document_is_empty(session: Session, tmp_path: Path) -> None:
    folder = tmp_path / "inputs" / "transcript"
    folder.mkdir(parents=True)
    (folder / "transcript.pdf").write_bytes(b"%PDF-1.4 locked or damaged")
    ((_, shown),) = gather_profile(session).documents
    assert shown != "pdf, 0 characters"


def test_a_split_resume_counts_as_changed_when_a_section_changes(tmp_path: Path) -> None:
    (tmp_path / "cv").mkdir()
    section = write(tmp_path / "cv" / "work.tex", "\\subsection{Robotics intern}")
    preamble = "\\input{glyphtounicode}\n\\begin{document}\n% \\input{old}\n"
    main = write(tmp_path / "main.tex", preamble + "\\input{cv/work.tex}\\end{document}")
    document, before = read_document(main), file_sha256(main)
    assert document.text.endswith("Robotics intern") and "old" not in document.text
    assert document.problems == ()
    write(section, "\\subsection{Robotics lead}")
    assert file_sha256(main) != before


def test_a_missing_section_is_named_and_nothing_outside_the_folder_is_read(tmp_path: Path) -> None:
    write(tmp_path / "secret.tex", "Private")
    folder = tmp_path / "resume"
    folder.mkdir()
    text = "\\begin{document}Jane\\input{../secret}\\input{main}\\input{gone}\\end{document}"
    document = read_document(write(folder / "main.tex", text))
    assert document.text == "Jane" and "../secret, gone" in document.problems[0]


def test_a_condition_inside_iffalse_does_not_switch_the_rest_on() -> None:
    off = "\\iffalse\nBarista\n\\ifdefined\\x Cook\\fi\nCashier\n\\fi"
    assert latex_to_text(f"Engineer\n{off}\nTutor").splitlines() == ["Engineer", "Tutor"]


def test_else_of_an_inner_condition() -> None:
    off = "\\iffalse\nBarista\n\\ifdefined\\x Cook\\else Waiter\\fi\nCashier\n\\fi"
    assert latex_to_text(f"Engineer\n{off}\nTutor").splitlines() == ["Engineer", "Tutor"]


@pytest.mark.parametrize(
    "command",
    [
        "\\import{sections/}{work}",
        "\\subimport{sections/}{work}",
        "\\input sections/work\n",
        '\\input{"sections/work"}',
        "\\newcommand*{\\sectiondir}{sections/}\\input{\\sectiondir work}",
    ],
)
def test_other_ways_to_join_files_are_read_or_reported(tmp_path: Path, command: str) -> None:
    (tmp_path / "sections").mkdir()
    write(tmp_path / "sections" / "work.tex", "Robotics intern")
    main = write(tmp_path / "main.tex", f"\\begin{{document}}Jane {command}\\end{{document}}")
    document = read_document(main)
    assert "Robotics intern" in document.text or document.problems


def test_a_document_without_facts_is_not_paid_for_every_night(
    session: Session, tmp_path: Path
) -> None:
    provider = FakeProvider("m", replies=['{"skills": []}'] * 20)
    strong = FakeProvider("s", replies=['{"skills": []}'] * 20)
    path = write(tmp_path / "transcript.txt", "Enrollment confirmed. No terms on record yet.")
    counts = []
    for _ in range(3):
        try:
            extract_and_save(
                session,
                Router([provider, strong]),
                "transcript",
                path,
                ProfileDoc(name="Jane Sample"),
                ["m", "s"],
            )
        except ValidationFailed:
            pass
        counts.append(len(provider.requests) + len(strong.requests))
    assert counts[2] == counts[0], counts
