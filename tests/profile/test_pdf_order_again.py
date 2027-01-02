"""Pages that a first version of `pdf_order` read worse than before (CH-387). Made-up data."""

from __future__ import annotations

from pathlib import Path

import pytest

from careerhub.profile.documents import read_document
from careerhub.profile.redact import transcript_text

Drawn = list[tuple[float, float, str]]


def read(folder: Path, drawn: Drawn) -> list[str]:
    """Write one page, drawing each text in the given order, and read it back."""
    body = "".join(f"BT /F1 10 Tf {x} {y} Td ({t}) Tj ET\n" for x, y, t in drawn).encode()
    parts = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(body), body),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    data, places = b"%PDF-1.4\n", []
    for number, part in enumerate(parts, start=1):
        places.append(len(data))
        data += b"%d 0 obj%s\nendobj\n" % (number, part)
    start = len(data)
    data += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % p for p in places)
    data += b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % start
    path = folder / "page.pdf"
    path.write_bytes(data)
    return read_document(path).text.strip().splitlines()


def column(x: float, y: float, lines: list[str]) -> Drawn:
    return [(x, y - 14 * n, text) for n, text in enumerate(lines)]


def by_rows(*columns: Drawn) -> Drawn:
    return sorted((t for c in columns for t in c), key=lambda t: (-t[1], t[0]))


FALL = ["Fall 2022", "CS 301 Algorithms A", "PHYS 201 Mechanics B"]
MORE = ["HIST 105 World History A", "STAT 310 Probability B"]
SPRING = ["Spring 2023", "CS 340 Databases A", "CS 350 Systems A"]


def test_a_birth_date_and_id_above_two_columns_stay_with_their_labels(tmp_path: Path) -> None:
    header = [
        (50, 700, "Name:"), (110, 700, "Jane Sample"),
        (240, 700, "Birthdate:"), (330, 700, "01/02/2003"),
        (240, 686, "Student ID:"), (330, 686, "900123"),
    ]  # fmt: skip
    lines = read(tmp_path, [*header, *by_rows(column(50, 660, FALL), column(320, 660, SPRING))])
    sent = transcript_text("\n".join(lines), "Jane Sample")
    assert "01/02/2003" not in sent
    assert "900123" not in sent


@pytest.mark.parametrize("by_row", [True, False])
def test_the_longer_left_term_keeps_its_last_courses(tmp_path: Path, by_row: bool) -> None:
    left, right = column(50, 660, FALL + MORE), column(320, 660, SPRING)
    first = column(50, 740, ["Fall 2021", "CS 101 Intro A", "MATH 151 Calculus B"])
    second = column(320, 740, ["Spring 2022", "CS 201 Structures A", "MATH 152 Calculus B"])
    drawn = by_rows(left, right) if by_row else [*first, *second, *left, *right]
    lines = read(tmp_path, drawn)
    assert lines.index(MORE[-1]) < lines.index("Spring 2023")


def test_terms_drawn_one_by_one_in_a_grid_stay_in_order(tmp_path: Path) -> None:
    drawn = [
        *column(50, 740, ["Fall 2021", "CS 101 Intro A", "MATH 151 Calculus B"]),
        *column(320, 740, ["Spring 2022", "CS 201 Structures A", "MATH 152 Calculus B"]),
        *column(50, 660, FALL),
        *column(320, 660, SPRING),
    ]
    assert read(tmp_path, drawn) == [text for _, _, text in drawn]


def test_a_transfer_table_keeps_each_course_beside_its_equivalent(tmp_path: Path) -> None:
    rows = [
        ("MAT 1033", "Fall 2020", "MATH 110", "Fall 2021"),
        ("ENC 1101", "Spring 2021", "ENG 110", "Fall 2021"),
    ]
    drawn = [
        (x, 700 - 14 * n, text)
        for n, row in enumerate(rows)
        for x, text in zip((50, 180, 320, 450), row, strict=True)
    ]
    assert read(tmp_path, drawn) == [" ".join(row) for row in rows]


def test_years_of_a_right_column_drawn_first_stay_in_it(tmp_path: Path) -> None:
    side = column(430, 700, ["Education", "State University", "2021 - 2025", "2017 - 2021"])
    main = column(50, 700, [f"Built thing number {n}" for n in range(6)])
    assert read(tmp_path, [*side, (50, 740, "Jane Sample"), *main])[:4] == [t for *_, t in side]
