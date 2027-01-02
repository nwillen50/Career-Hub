"""Read an alumni or contact list in whatever layout it comes in (CH-100).

The user does not know in advance what an export looks like, so nothing about the file is
hard-coded: the delimiter is sniffed, `.xlsx` files are read from their first sheet (or `--sheet`),
title rows above the header are skipped, and columns are matched by *synonyms* ("Employer",
"Current Company", "Organisation" are all the company), ignoring case, spacing, and punctuation. The
synonym table is one data structure, `SYNONYMS`, easy to extend. Only name and company are required.
Nothing here prints or logs a person's details.
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any

from careerhub.core.people import first_name_first
from careerhub.core.textfile import decode_text, unclosed_quote
from careerhub.profile.files import ProfileFileError

#: Field -> the column names that mean it (already normalized: lowercase letters and digits only).
#: The most exact name comes first: "Job Title" wins over "Title", which may hold "Dr." (CH-337).
SYNONYMS: dict[str, tuple[str, ...]] = {
    "name": ("fullname", "alumniname", "name", "contactname", "person", "contact"),
    "first": ("first", "firstname", "givenname", "forename"),
    "last": ("last", "lastname", "surname", "familyname"),
    "company": (
        "currentemployer", "currentcompany", "employer", "employername", "company",
        "companyname", "workplace", "firm", "organization", "organisation",
    ),
    "title": ("jobtitle", "currenttitle", "currentposition", "position", "role", "title"),
    "email": ("email", "emailaddress", "mail", "primaryemail"),
    "url": ("linkedinurl", "linkedinprofile", "linkedin", "profileurl", "profile", "url"),
    "group": ("group", "club", "program", "programme", "organizationtype", "affiliation"),
    "school": ("school", "college", "university", "almamater", "institution", "alumniof"),
    "class_year": ("classyear", "graduationyear", "gradyear", "class", "year", "cohort"),
    "major": ("major", "degree", "concentration", "fieldofstudy"),
    "location": ("location", "city", "region", "metro"),
}  # fmt: skip
EXTRA_FIELDS = ("class_year", "major", "location")  # kept in a new person's notes
HEADER_SEARCH_ROWS = 30
#: Name columns that often hold an email or a phone number when there are first and last names too.
_VAGUE_NAMES = ("contact", "contactname", "person")
#: Spreadsheets that are not read, and would look like text without a header.
_OTHER_SPREADSHEETS = (".xls", ".numbers", ".ods")
#: What may stand between two cells of a text file.
_DELIMITERS = ",;\t|"
EXCEL_ROWS = 1_048_576  # the last row an Excel sheet can have
MAX_ROWS = 50_000
#: A spreadsheet row is read only this far to the right (a sheet can declare thousands of columns).
MAX_COLUMNS = 200
#: An Excel file is a zip: the most its sheets may unpack to, so a small one can't fill the memory.
MAX_UNPACKED = 100 * 1024 * 1024


def normalize(header: str) -> str:
    """Lowercase and keep letters and digits only, so "E-mail Address" matches "emailaddress"."""
    return re.sub(r"[^a-z0-9]", "", header.lower())


@dataclass
class Table:
    """The cells of a list, from its header row down."""

    header: list[str]
    rows: list[list[str]]
    header_row: int  # 1-based position in the file, for the preview
    mapping: dict[str, int] = field(default_factory=dict)  # field -> column index
    ignored: list[str] = field(default_factory=list)  # headers that matched nothing
    truncated: bool = False  # the file had more than MAX_ROWS rows; the rest were not read

    def get(self, row: list[str], name: str) -> str:
        """Return the cell for field `name` in `row` (empty if unmapped or short)."""
        index = self.mapping.get(name)
        return row[index].strip() if index is not None and index < len(row) else ""

    @property
    def has_degree_program(self) -> bool:
        """Say whether the group column is headed "Program": often a degree, not a club."""
        index = self.mapping.get("group")
        return index is not None and normalize(self.header[index]) in ("program", "programme")

    @property
    def has_name(self) -> bool:
        """Say whether a person's name can be built (a name column, or first plus last)."""
        return "name" in self.mapping or {"first", "last"} <= self.mapping.keys()

    def person_name(self, row: list[str]) -> str:
        """Return the person's full name from the name column or first and last."""
        full = first_name_first(self.get(row, "name"))
        return full or " ".join(f"{self.get(row, 'first')} {self.get(row, 'last')}".split())


def _best_header(sample: str, delimiter: str) -> int:
    """Count the known column names in the best of the first rows, if cells end at `delimiter`."""
    rows = csv.reader(io.StringIO(sample, newline=""), delimiter=delimiter, skipinitialspace=True)
    try:
        return max((_score(row) for row in islice(rows, HEADER_SEARCH_ROWS)), default=0)
    except csv.Error:  # a cell too long for the reader, with a mark that isn't the right one
        return 0


def _read_delimited(path: Path) -> tuple[list[list[str]], bool]:
    text = decode_text(path.read_bytes())
    sample = text[:8192]
    if path.suffix.lower() == ".tsv":
        delimiter = "\t"
    else:
        try:
            guess = csv.Sniffer().sniff(sample, delimiters=_DELIMITERS).delimiter
        except csv.Error:
            guess = ","
        # The sniffer can be wrong when a quoted cell holds "; " (CH-344). Unless its choice gives a
        # header, the columns we know decide.
        delimiter = guess
        if _best_header(sample, guess) < 2:
            delimiter = max((guess, *_DELIMITERS), key=lambda mark: _best_header(sample, mark))
    if (line := unclosed_quote(text, delimiter)) is not None:
        raise ProfileFileError(
            f'{path.name} opens a quote (") in the row at line {line} and never closes it, so the '
            "rows after it can't be read. Correct that row and import the file again."
        )
    # In a typed list a space follows each comma, and a quote after it opens a cell too (CH-369).
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, skipinitialspace=True)
    rows: list[list[str]] = []
    for row in reader:
        rows.append(row)
        if len(rows) > MAX_ROWS:
            return rows[:MAX_ROWS], True
    return rows, False


class _Carried(str):
    """What a cell under a merged one stands for. Only the first cell of the block holds it."""

    __slots__ = ()


_MERGED = re.compile(rb'<(?:\w+:)?mergeCell [^>]*?ref="([A-Z]{1,3})(\d{1,7}):[A-Z]{1,3}(\d{1,7})"')


def _merged_blocks(path: Path, worksheet: Any) -> dict[tuple[int, int], int]:
    """Return the last row of each block of merged cells, by the row and column it begins at.

    One company merged over several people was the company of the first one only (CH-386). The
    reader for large files leaves merged cells out, so they are looked up in the sheet's own XML.
    """
    from openpyxl.utils import column_index_from_string

    with zipfile.ZipFile(path) as packed:
        name = str(getattr(worksheet, "_worksheet_path", "")).lstrip("/")
        xml = packed.read(name) if name in packed.namelist() else b""
    blocks = {}
    for column, first, last in _MERGED.findall(xml):
        if int(last) > int(first):
            blocks[int(first), column_index_from_string(column.decode())] = int(last)
    return blocks


def _read_excel(path: Path, sheet: str | None) -> tuple[list[list[str]], bool]:
    import openpyxl

    with zipfile.ZipFile(path) as packed:
        sizes = [item.file_size for item in packed.infolist() if item.filename.endswith(".xml")]
    if sum(sizes) > MAX_UNPACKED:
        raise ProfileFileError(f"{path.name} is too large once opened: save it as CSV instead.")
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet is not None and sheet not in workbook.sheetnames:
            raise ProfileFileError(f"{path.name} has no sheet named {sheet!r}.")
        worksheet = workbook[sheet] if sheet else workbook.worksheets[0]
        blocks = _merged_blocks(path, worksheet)
        open_blocks: dict[int, tuple[int, str]] = {}  # by column: its last row, and its value
        rows: list[list[str]] = []
        if hasattr(worksheet, "reset_dimensions"):
            worksheet.reset_dimensions()  # some exporters write a wrong size, which hid every row
        for number, values in enumerate(
            worksheet.iter_rows(values_only=True, max_col=MAX_COLUMNS), start=1
        ):
            if number > EXCEL_ROWS:  # a damaged row number: the gap before it never ends (CH-365)
                return rows, True
            row = ["" if cell is None else str(cell) for cell in values]
            if blocks and any(cell.strip() for cell in row):  # else there is nobody
                _carry_down(row, number, blocks, open_blocks)
            while row and not row[-1].strip():
                row.pop()  # a sheet can pad every row with empty cells out to its declared width
            if not row:
                continue  # blank formatted rows must not use up the row limit
            rows.append(row)
            if len(rows) > MAX_ROWS:
                return rows[:MAX_ROWS], True
        return rows, False
    finally:
        workbook.close()


def _carry_down(
    row: list[str],
    number: int,
    blocks: dict[tuple[int, int], int],
    open_blocks: dict[int, tuple[int, str]],
) -> None:
    """Fill the cells of `row` that belong to a merged block above, and note the blocks it begins."""
    header = _score(row) >= 2  # "Name" merged over two rows of headings is nobody's name
    for column, cell in enumerate(row, start=1):
        last, value = open_blocks.get(column, (0, ""))
        if cell.strip():
            open_blocks.pop(column, None)
            if (number, column) in blocks and not header:
                open_blocks[column] = blocks[number, column], cell
        elif number <= last:
            row[column - 1] = _Carried(value)


def _is_binary(path: Path) -> bool:
    """Say whether a file is a real old Excel, Numbers or ODS file, not text with that ending."""
    with path.open("rb") as file:
        return file.read(4) in (b"\xd0\xcf\x11\xe0", b"PK\x03\x04")


def other_sheets(path: Path) -> str:
    """Say how to read another sheet, if an Excel file has more than one."""
    if path.suffix.lower() not in (".xlsx", ".xlsm"):
        return ""
    import openpyxl

    workbook = openpyxl.load_workbook(path, read_only=True)
    try:
        names = workbook.sheetnames
    finally:
        workbook.close()
    if len(names) < 2:
        return ""
    return f" It has several sheets ({', '.join(names)}): name the right one with --sheet."


def _score(row: list[str]) -> int:
    """Count the cells of `row` that look like known column names."""
    known = {name for names in SYNONYMS.values() for name in names}
    return sum(normalize(cell) in known for cell in row)


def read_table(
    path: Path, sheet: str | None = None, overrides: dict[str, str] | None = None
) -> Table:
    """Read `path` into a `Table` with its columns mapped. Raises `ProfileFileError` if unreadable.

    `overrides` maps a field to the exact header to use for it (for example
    `{"company": "Current Employer"}`).
    """
    if not path.exists():
        raise ProfileFileError(f"{path.name} does not exist.")
    if path.suffix.lower() in _OTHER_SPREADSHEETS and _is_binary(path):
        raise ProfileFileError(f"{path.name} can't be read: save it as .xlsx or CSV and use that.")
    try:
        if path.suffix.lower() in (".xlsx", ".xlsm"):
            cells, truncated = _read_excel(path, sheet)
        else:
            cells, truncated = _read_delimited(path)
    except ProfileFileError:
        raise
    except Exception as error:  # a damaged file must not crash; the error carries no content
        raise ProfileFileError(f"{path.name} could not be read ({type(error).__name__}).") from None
    top = cells[:HEADER_SEARCH_ROWS]
    scored = [(_score(row), index) for index, row in enumerate(top)]
    best = next(((s, i) for s, i in scored if s >= 2), None) or next(
        ((s, i) for s, i in scored if s >= 1), None
    )
    if best is None:
        raise ProfileFileError(
            f"{path.name}: no header row was found (looked at the first 30 rows)."
            f"{other_sheets(path)}"
        )
    index = best[1]
    header = [cell.strip() for cell in cells[index]]
    again = [normalize(cell) for cell in header]  # printed on each page of a long list (CH-386)
    rows = [
        row
        for row in cells[index + 1 :]
        if any(cell.strip() for cell in row) and [normalize(cell) for cell in row] != again
    ]
    table = Table(header, rows, header_row=index + 1, truncated=truncated)
    _map_columns(table, overrides or {})
    # A name merged over two rows is one person with two emails or phones.
    names = [table.mapping[f] for f in ("name", "first", "last") if f in table.mapping]
    table.rows = [
        row for row in rows if not any(isinstance(cell, _Carried) for cell in _at(row, names))
    ]
    return table


def _at(row: list[str], columns: list[int]) -> list[str]:
    return [row[column] for column in columns if column < len(row)]


def _map_columns(table: Table, overrides: dict[str, str]) -> None:
    """Match each field to its most exact column by synonym, honoring `overrides`.

    With a first and a last name, a vague name column ("Contact") is not needed.
    """
    by_header = {normalize(h): i for i, h in reversed(list(enumerate(table.header))) if h}
    for field_name, header in overrides.items():
        if field_name not in SYNONYMS:
            raise ProfileFileError(
                f"Unknown field {field_name!r}; use one of {', '.join(SYNONYMS)}."
            )
        if normalize(header) not in by_header:
            raise ProfileFileError(f"There is no column called {header!r} in the file.")
        table.mapping[field_name] = by_header[normalize(header)]
    taken = set(table.mapping.values())
    for field_name, names in SYNONYMS.items():
        if field_name not in table.mapping:
            columns = (by_header[name] for name in names if name in by_header)
            index = next((i for i in columns if i not in taken), None)
            if index is not None:
                table.mapping[field_name] = index
    if "name" not in overrides and {"first", "last"} <= table.mapping.keys():
        index = table.mapping.get("name")
        if index is not None and normalize(table.header[index]) in _VAGUE_NAMES:
            del table.mapping["name"]
    used = set(table.mapping.values())
    table.ignored += [h for i, h in enumerate(table.header) if h and i not in used]
