"""A PDF is read in the order a person reads it, where that is certain (CH-387). Invented people."""

from __future__ import annotations

from pathlib import Path

import pypdfium2 as pdfium
import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.profile.documents import read_document
from careerhub.profile.pdf_order import pieces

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


def read(path: Path, texts: list[tuple[int, int, str]]) -> list[str]:
    """Draw the texts in this order, and return the lines that are read."""
    return read_document(pdf(path / "d.pdf", texts)).text.split("\n")


FLOATED = [
    (430, 700, "Jun 2026 - Aug 2026"),
    (455, 685, "Boston, MA, US"),
    (430, 640, "Sep 2024 - May 2026"),
    (72, 700, "Machine Learning Intern, Harbor Robotics"),
    (72, 685, "Perception team"),
    (72, 670, "Cut latency by 38% in 2026"),
    (72, 640, "Barista, Grove Cafe"),
]


def right_aligned(
    texts: list[tuple[int, int, str]], margin: int = 540
) -> list[tuple[int, int, str]]:
    """Move the texts at the right so that all end at one margin (Helvetica's widths, 9 points)."""
    narrow = {
        " ": 278,
        ",": 278,
        "-": 333,
        "t": 278,
        "r": 333,
        "f": 278,
        "l": 222,
        "i": 222,
        "J": 500,
    }
    wide = {
        "M": 833,
        "m": 833,
        "A": 667,
        "S": 667,
        "B": 667,
        "P": 667,
        "G": 778,
        "U": 722,
        "c": 500,
        "y": 500,
        "s": 500,
    }
    size = {**narrow, **wide}
    return [
        (margin - round(sum(size.get(c, 556) for c in t) * 9 / 1000) if x > 300 else x, y, t)
        for x, y, t in texts
    ]


def test_dates_a_browser_drew_first_stand_beside_their_job(tmp_path: Path) -> None:
    """Chrome's "Save as PDF" draws everything with `float: right` before the running text."""
    assert read(tmp_path, right_aligned(FLOATED)) == [
        "Machine Learning Intern, Harbor Robotics Jun 2026 - Aug 2026",
        "Perception team Boston, MA, US",
        "Cut latency by 38% in 2026",
        "Barista, Grove Cafe Sep 2024 - May 2026",
    ]


def test_a_sidebar_before_them_stays_first(tmp_path: Path) -> None:
    texts = [(20, 720, "Skills"), (20, 560, "Optics"), *right_aligned(FLOATED)]
    lines = read(tmp_path, texts)
    assert lines[:2] == ["Skills", "Optics"]
    assert "Barista, Grove Cafe Sep 2024 - May 2026" in lines


def test_a_column_of_awards_drawn_first_stays_a_column(tmp_path: Path) -> None:
    """Its lines begin at one place and end anywhere, and say nothing about the jobs beside them."""
    awards = [
        (400, 700, "Dean's List 2024"),
        (400, 685, "Physics Prize 2025"),
        (400, 640, "2026 Fellow"),
    ]
    lines = read(tmp_path, [*awards, *FLOATED[3:]])
    assert lines[:3] == ["Dean's List 2024", "Physics Prize 2025", "2026 Fellow"]


LEFT = [
    "Fall 2023",
    "CS 2500 Fundamentals of CS 4.00 A",
    "CS 1800 Discrete 4.00 B+",
    "Term GPA 3.7",
]
RIGHT = [
    "2027 Spring (In Progress)",
    "CS 4100 Artificial Intelligence 4.00",
    "DS 4400 ML 1 4.00",
    "",
]


def test_two_terms_side_by_side_are_read_one_after_the_other(tmp_path: Path) -> None:
    drawn = [(36, 740, "Northfield College")]
    for row, (one, two) in enumerate(zip(LEFT, RIGHT, strict=True)):
        drawn += [(36, 700 - 12 * row, one)] + ([(320, 700 - 12 * row, two)] if two else [])
    drawn.append((36, 600, "Cumulative GPA 3.8"))
    assert read(tmp_path, drawn) == [
        "Northfield College", *LEFT[:3], *RIGHT[:3], LEFT[3], "Cumulative GPA 3.8",
    ]  # fmt: skip


@pytest.mark.parametrize(
    "drawn",
    [
        # The left column in one go, then the right one.
        [(36, 700 - 12 * n, t) for n, t in enumerate(LEFT)]
        + [(320, 700 - 12 * n, t) for n, t in enumerate(RIGHT) if t],
        # One course, what it needs, and a name on each line: a table.
        [
            (x, 700 - 12 * n, t)
            for n, row in enumerate(
                [("CS 2500", "CS 1800", "Design"), ("CS 3500", "CS 2500", "Objects")]
            )
            for x, t in zip((36, 120, 200), row, strict=True)
        ],
        # An ordinary resume, each date drawn with its line.
        [t for pair in zip(FLOATED[3:5], FLOATED[:2], strict=True) for t in pair],
    ],
)
def test_other_pages_are_read_as_they_were_drawn(
    tmp_path: Path, drawn: list[tuple[int, int, str]]
) -> None:
    page = pdfium.PdfDocument(str(pdf(tmp_path / "d.pdf", drawn)))[0].get_textpage()
    before = page.get_text_range().replace("\r", "").split("\n")
    assert read(tmp_path, drawn) == [" ".join(line.split()) for line in before]


class OnePage:
    """A page of characters, each with its place, as PDFium gives them."""

    def __init__(self, chars: list[tuple[str, float, float, float]]) -> None:
        self.chars = chars

    def count_chars(self) -> int:
        return len(self.chars)

    def get_text_range(self, index: int, count: int) -> str:
        return self.chars[index][0]

    def get_charbox(self, index: int, loose: bool) -> tuple[float, float, float, float]:
        _, left, right, bottom = self.chars[index]
        return left, bottom, right, bottom + 10


def test_a_ligature_and_kerning_break_no_word() -> None:
    """The letters of "ffi" share one place, and a letter may reach over the one before it."""
    chars = [("o", 0, 5, 0), ("f", 5, 14, 0), ("f", 5, 14, 0), ("i", 5, 14, 0), ("c", 14, 19, 0)]
    chars += [("", 0, 0, 0), ("e", 17, 22, 0), (" ", 22, 25, 0), ("T", 25, 32, 0), ("r", 29, 33, 0)]
    chars += [("x", 60, 65, 0), ("\n", 65, 65, 0), ("y", 0, 5, 30)]
    assert [piece.text for piece in pieces(OnePage(chars))] == ["office Tr", "x", "y"]
