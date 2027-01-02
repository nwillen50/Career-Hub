"""Resumes and transcripts as LaTeX and narrow columns leave them (CH-385). Invented people."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Person
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.profile.contact_names import contact_remover, request_without_contacts
from careerhub.profile.documents import _join_accents, latex_to_text, read_document
from careerhub.profile.extract import build_request
from careerhub.profile.models import ProfileDoc
from careerhub.profile.redact import personal_text, transcript_text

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


@pytest.mark.parametrize(
    ("source", "kept"),
    [
        (r"\textbf{Tufts University}\hfill\textbf{May 2027}", "May 2027"),
        (r"\noindent\textbf{Harbor Robotics}", "Harbor Robotics"),
        (r"\begin{itemize}\item\textbf{Python}: 4 years\end{itemize}", "Python"),
        (r"\columnbreak\section*{Education} Tufts", "Education"),
    ],
)
def test_latex_keeps_the_word_after_two_commands_in_a_row(source: str, kept: str) -> None:
    assert kept in latex_to_text(source)


def test_names_with_accents_from_a_plain_latex_pdf_are_removed(
    tmp_path: Path, session: Session
) -> None:
    """Pdflatex without `\\usepackage[T1]{fontenc}` draws the accent and the letter apart."""
    session.add(Person(full_name="Zo\u00eb Lindgren"))
    session.commit()
    drawn = [(72, 700, "Jos\u00b4e M\u00a8uller"), (72, 680, "Advisor: Zo\u00a8e Lindgren, Lund")]
    text = read_document(pdf(tmp_path / "r.pdf", drawn)).text
    hide = contact_remover(session)
    request = build_request("resume", text, ProfileDoc(name="Jose Muller"), hide)
    prompt = request_without_contacts(session, request).prompt
    left = [part for part in ("uller", "Lindgren") if part in prompt]
    assert not left, prompt.split("=== DOCUMENT START ===")[1]


def test_birth_date_beside_moderncvs_star_is_removed() -> None:
    page = (
        "Maya Lindqvist\nResume\n48 Elm Street\nSomerville, MA 02144\nUSA\n\u2217 14 March 2004\n"
    )
    assert "2004" not in personal_text(page + "US citizen", NAME)


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ("UFID: 1234-5678", "5678"),
        ("UT EID: ml12345", "ml12345"),
        ("NetID mlq23", "mlq23"),
        ("LINDQVIST,MAYA ELIN   PAGE 1 OF 2", "ELIN"),
        ("Name: Lindqvist, Maya Elin Student ID: U01234567", "Elin"),
        ("4501 El Camino Real, Palo Alto, CA 94306", "4501"),
        ("48 Elm St., Apt. 3, Somerville, MA 02144", "Apt. 3"),
    ],
)
def test_transcript_headings_leave_nothing_private(line: str, secret: str) -> None:
    assert secret not in transcript_text(line, NAME)


def test_a_link_broken_over_two_lines_leaves_no_username(tmp_path: Path) -> None:
    drawn = [
        (40, 700, "CONTACT"),
        (40, 688, "github.com/"),
        (40, 676, "mlq99"),
        (40, 650, "SKILLS"),
    ]
    assert "mlq99" not in sent("resume", pdf(tmp_path / "r.pdf", drawn))


@pytest.mark.parametrize(
    "text",
    [
        "4.5 stars * 14 March 2004 users",
        "* 14 March 2026\nIntern at Harbor Robotics",
        "Built a login 2FA flow; user name lookup in 3 ms",
        "2024 Palo Alto Networks, Santa Clara, CA",
        "See github.com/\n\nEducation",
    ],
)
def test_ordinary_lines_of_a_resume_stay(text: str) -> None:
    assert personal_text(text, NAME) == text.replace("github.com/", "[link]")


@pytest.mark.parametrize(
    ("source", "text"),
    [
        (r"\textbf{A}\quad\textit{B}\\ \small\textsc{C} d", "A B\nC d"),
        (r"\section*{Education}\vspace{2pt}\textbf{Tufts}", "Education"),
        (r"\LaTeX\ and \TeX{} tools", "tools"),
    ],
)
def test_other_latex_reads_as_before(source: str, text: str) -> None:
    assert text in latex_to_text(source)


@pytest.mark.parametrize(
    ("drawn", "text"),
    [
        ("Universit`e de Montr\u00b4eal", "Universit\u00e8 de Montr\u00e9al"),
        ("Franc\u00b8ois S\u00b8ahin", "Fran\u00e7ois \u015eahin"),
        ("run `make test` here", "run `make test` here"),
        ("5\u00b4 11", "5\u00b4 11"),
    ],
)
def test_accents_drawn_alone_join_their_letter(drawn: str, text: str) -> None:
    assert _join_accents(drawn) == text


@pytest.mark.parametrize(
    "line",
    [
        "3M Company, Saint Paul, MN 55144",
        "24 Hour Fitness, Carlsbad, CA 92008",
        "6/22 - 8/22 Acme Robotics, Boston, MA 02110",
        "Project 2 Maple Labs, Boston, MA 02110",
    ],
)
def test_employer_before_a_city_and_zip_stays(line: str) -> None:
    assert line.partition(",")[0] in personal_text(line, NAME)


def test_capitals_do_not_hang() -> None:
    start = time.monotonic()
    personal_text("1 A," + "A" * 250, NAME)
    assert time.monotonic() - start < 0.5


@pytest.mark.parametrize("line", ["* Python 3\n2019", "* Calculus 2 2019", "* 5 talks 2019"])
def test_bullet_that_is_no_date_stays(line: str) -> None:
    assert transcript_text(line, NAME) == line
    assert personal_text(line, NAME) == line


@pytest.mark.parametrize("line", ["Bachelor\u00b4s degree", "`pandas` and `numpy` are used"])
def test_accent_used_as_a_quote_stays(line: str) -> None:
    assert _join_accents(line) == line
    for text in ("the students\u00b4 association", "I\u00b4m a student"):
        assert _join_accents(text) == text
    assert _join_accents("Jos\u00b4 e") == "Jos\u00e9"


def test_heading_after_an_empty_account_link_stays() -> None:
    assert "Experience" in personal_text("github.com/\nExperience\nAcme", NAME)


@pytest.mark.parametrize(
    "line",
    ["* June 10, 2019", "* 15 August 2019", "Jun 22 - Aug 22 Acme Robotics, Boston, MA 02110"],
)
def test_an_awards_date_and_a_jobs_line_stay(line: str) -> None:
    assert line.partition(",")[0] in personal_text(line, NAME)


@pytest.mark.parametrize(
    "line", ["4501 El Camino Real, Palo Alto, CA 94306", "Home: 12 Avenida Norte, Austin, TX 78701"]
)
def test_a_street_without_a_word_for_it_goes(line: str) -> None:
    assert not any(word in personal_text(line, NAME) for word in ("4501", "Camino", "Avenida"))
