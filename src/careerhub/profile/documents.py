"""Read the text of a resume or transcript in any common format (CH-90).

`read_document(path)` returns the plain text plus what is known about the file (format, page
count, character count) and a list of **problems**. It never raises for a bad file and never puts
document text into a problem, a log, or an error, because the text is Personal data.

Formats: `.tex`, `.pdf` (pypdfium2), `.docx` (python-docx), `.txt`, `.md`; `.doc`, `.rtf`, `.odt`
through macOS's built-in `textutil` (on other systems they are reported as Mac-only); `.pages` is
reported as "export it as PDF". A PDF with almost no text layer is reported as scanned, because it
needs text recognition (a follow-up that runs on the Mac).
"""

from __future__ import annotations

import re
import subprocess
import sys
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from careerhub.core.textfile import decode_text
from careerhub.profile.pdf_order import reordered

#: Files bigger than this are refused, so a huge file can't use all memory.
MAX_FILE_BYTES = 20 * 1024 * 1024
#: A Word file is a zip: the most it may unpack to in all, and for its text.
MAX_UNPACKED = 100 * 1024 * 1024
MAX_DOCX_TEXT = 20 * 1024 * 1024
#: Fewer characters per page than this means the PDF has no real text layer (a scan).
SCANNED_CHARS_PER_PAGE = 20
TEXTUTIL_FORMATS = {".doc", ".rtf", ".odt"}
SUPPORTED = (".tex", ".pdf", ".docx", ".txt", ".md", *sorted(TEXTUTIL_FORMATS))


#: The address of a link, where "%" is a character: "\\href{https://example.com/my%20site}{...}".
_ADDRESS = re.compile(r"\\(?:href|url|nolinkurl)\s*\{[^{}\n]*\}")
_COMMENT = re.compile(r"(?<!\\)((?:\\\\)*)%.*")
#: A line break: "\\" or "\\[2pt]". Read first, since "\\Python" holds no command "\Python".
_LINE_BREAK = re.compile(r"\\\\\*?(?:\[[^\]\n]{0,40}\])?")
_ENVIRONMENT = re.compile(r"\\(?:begin|end)\{[^}]*\}")
_COMMAND_WITH_ARG = re.compile(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?\{([^{}]*)\}")
_BARE_COMMAND = re.compile(r"\\[a-zA-Z]+\*?")
_ESCAPED = re.compile(r"\\([_&%#$])")


_ACCENTS = {
    "`": "\u0300", "'": "\u0301", "^": "\u0302", "~": "\u0303", "=": "\u0304", "u": "\u0306",
    ".": "\u0307", '"': "\u0308", "r": "\u030a", "H": "\u030b", "v": "\u030c", "c": "\u0327",
    "k": "\u0328",
}  # fmt: skip
_ACCENT = re.compile(r"\\(?:([`'^~=.\"])\s*\{?\\?([A-Za-z])\}?|([uvHcrk])\s*\{([A-Za-z])\})")
_SPECIAL = {r"\ss": "ß", r"\o": "ø", r"\O": "Ø", r"\ae": "æ", r"\AE": "Æ", r"\l": "ł"}
_SPECIAL |= {
    r"\L": "Ł",
    r"\aa": "å",
    r"\AA": "Å",
    r"\oe": "œ",
    r"\OE": "Œ",
    r"\dj": "đ",
    r"\DJ": "Đ",
}


#: The end of one argument and the start of the next, or of another command: "}{", "}\\textbf". They
#: print apart, so they are kept apart; joined ("JordanSample"), a name or a phone number could not
#: be recognized and removed before a model reads the text (CH-266).
_NEXT_ARGUMENT = re.compile(r"\}[ \t]*(?=\{|\\[A-Za-z])")
# "~" and "\," print as a space, but "/~name" is a home page: split, its name would be left behind.
_SPACES = re.compile(r"(?<![\\/])~|\\[,;: ]")
_INVISIBLE = re.compile(r"\\[-/!]")  # "\-" (a place to hyphenate) and similar print as nothing


#: Resume templates name a fact by its command. Without it, "14 March 2004" and "mlindgren" could
#: not be recognized and removed before a model reads the text (CH-342).
_CV_BIRTH = re.compile(r"\\(?:dateofbirth|born|birthday)\s*\{([^{}]*)\}")
_CV_ACCOUNT = re.compile(
    r"\\(?:github|gitlab|linkedin|twitter|kaggle|medium|orcid|skype|telegram)\s*\{([^{}]*)\}"
    r"|\\social\s*\[[^\]]*\]\s*\{([^{}]*)\}"
)
#: What LaTeX itself skips: old jobs kept in the file must not be taken for facts (CH-336).
_COMMENT_BLOCK = re.compile(r"\\begin\{comment\}.*?(?:\\end\{comment\}|\Z)", re.DOTALL)
#: What opens, turns and closes a condition. "\iff" is an arrow, and "\ifthenelse" closes itself.
_CONDITION = re.compile(r"\\(if(?!f(?![A-Za-z])|thenelse)[A-Za-z@]*|else|fi)(?![A-Za-z@])")
#: Another file of the same resume: "\input{sections/experience}".
_PART = re.compile(
    r"\\(?:input|include|subfile)\s*\{(?P<name>[^{}\n]{1,200})\}"
    r"|\\input[ \t]+(?P<bare>[^\s{}\\]{1,200})"
    r"|\\(?:sub)?import\*?\s*\{(?P<folder>[^{}\n]{0,200})\}\s*\{(?P<file>[^{}\n]{1,200})\}"
)
#: Resumes nest their files once or twice; more is a file that includes itself.
_MAX_PARTS = 50


def _without_comments(source: str) -> str:
    """Remove what LaTeX skips: `%` comments and switched-off blocks."""
    source = _ADDRESS.sub(lambda m: re.sub(r"(?<!\\)%", r"\\%", m[0]), source)  # (CH-351)
    text = _COMMENT_BLOCK.sub("\n", _COMMENT.sub(r"\1", source))
    kept, position, depth = [], 0, 0  # depth: how many conditions are open since "\iffalse"
    for found in _CONDITION.finditer(text):
        word = found[1]
        if depth == 0:
            if word == "iffalse":
                kept.append(text[position : found.start()])
                depth = 1
        elif word.startswith("if"):
            depth += 1
        elif word == "fi" or depth == 1:  # an "\else" switches on again only at our own level
            depth -= 1
            position = found.end()
    if depth == 0:
        kept.append(text[position:])
    return "\n".join(kept)


def _part_path(folder: Path, name: str) -> Path | None:
    r"""Return the file that `\input{name}` means, if it is inside `folder`."""
    for given in (name, f"{name}.tex"):  # LaTeX leaves the ending out
        try:
            path = (folder / given.strip()).resolve()
            if path.is_relative_to(folder.resolve()) and path.is_file():
                return path if path.stat().st_size <= MAX_FILE_BYTES else None
        except (OSError, ValueError):
            return None
    return None


def latex_parts(main: Path) -> tuple[str, list[Path], list[str]]:
    r"""Return a LaTeX resume with its other files put in place, those files, and any not found.

    Awesome-CV and many Overleaf templates keep each section in a file of its own (CH-336). Names
    count from the main file's folder, as in LaTeX. Before `\begin{document}` there are only
    settings ("\input{glyphtounicode}"), so files named there are left alone.
    """
    used: list[Path] = []
    missing: list[str] = []

    def fill(source: str, around: tuple[Path, ...]) -> str:
        def part(found: re.Match[str]) -> str:
            name = found["name"] or found["bare"] or f"{found['folder']}/{found['file']}"
            path = _part_path(main.parent, name)
            if path is None:
                missing.append(name.strip())
                return "\n"
            if path in around or len(used) >= _MAX_PARTS:
                return "\n"
            used.append(path)
            text = _without_comments(decode_text(path.read_bytes()))
            _, begin, body = text.partition("\\begin{document}")  # a "subfile" is a whole document
            return "\n" + fill(body if begin else text, (*around, path)) + "\n"

        return _PART.sub(part, source)

    source = _without_comments(decode_text(main.read_bytes()))
    settings, begin, body = source.partition("\\begin{document}")
    if not begin:
        settings, body = "", source
    return settings + begin + fill(body, (main.resolve(),)), used, missing


def _read_latex(path: Path) -> DocumentText:
    """Read a LaTeX resume with the files it is split into."""
    source, _, missing = latex_parts(path)
    problems: tuple[str, ...] = ()
    if missing:
        names = ", ".join(dict.fromkeys(missing))
        problems = (
            f"{path.name} uses {names}, which can't be found beside it, so "
            "that part was not read. Put the whole LaTeX folder there, or use the PDF.",
        )
    return DocumentText(latex_to_text(source).replace("\x00", ""), "tex", None, problems)


def _accented(match: re.Match[str]) -> str:
    """Turn a LaTeX accent command (acute e, cedilla c...) into the accented letter."""
    mark = match.group(1) or match.group(3)
    letter = match.group(2) or match.group(4)
    return unicodedata.normalize("NFC", letter + _ACCENTS[mark])


def latex_to_text(source: str) -> str:
    """Reduce LaTeX source to readable text: comments, commands, and braces removed."""
    text = _LINE_BREAK.sub("\n", _without_comments(source))
    text = _CV_BIRTH.sub(r"\nDate of birth: \1\n", text)
    # A link to the account: links are removed, whatever the username looks like.
    text = _CV_ACCOUNT.sub(lambda m: f"\nhttps://example.com/{(m[1] or m[2]).strip()}\n", text)
    text = _ESCAPED.sub(r"\1", text)
    text = _ACCENT.sub(_accented, text)
    for command, letter in _SPECIAL.items():
        text = re.sub(re.escape(command) + r"(?![A-Za-z])\s?", letter, text)
    text = _INVISIBLE.sub("", _SPACES.sub(" ", text))
    text = _ENVIRONMENT.sub("\n", text)
    text = _NEXT_ARGUMENT.sub("} ", text)
    # "\\hfill\\textbf{May}" unwrapped to "\\hfillMay": the word went too (CH-385).
    text = re.sub(r"(\\[A-Za-z]+\*?)(?=\\[A-Za-z])", r"\1 ", text)
    for _ in range(5):  # unwrap nested \textbf{\emph{...}}
        text = _COMMAND_WITH_ARG.sub(r"\1", text)
    text = _BARE_COMMAND.sub(" ", text)
    text = re.sub(r"[{}]", "", text)
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


@dataclass(frozen=True)
class DocumentText:
    """What was read from one file. `text` is empty when `problems` says why."""

    text: str
    format: str
    pages: int | None
    problems: tuple[str, ...] = ()

    @property
    def chars(self) -> int:
        """The number of characters of text (safe to show; the text itself is not)."""
        return len(self.text)


def read_document(path: Path) -> DocumentText:
    """Return the text of `path`, or an empty text with the reasons in `problems`."""
    suffix = path.suffix.lower()
    kind = suffix.lstrip(".") or "unknown"

    def fail(message: str) -> DocumentText:
        return DocumentText("", kind, None, (message,))

    if suffix == ".pages":
        return fail("Pages files can't be read: export it as PDF from Pages and use that.")
    if suffix not in SUPPORTED:
        return fail(
            f"Unsupported format {suffix or '(none)'!r}. Use one of: {', '.join(SUPPORTED)}."
        )
    try:
        if not path.is_file():
            return fail("The file does not exist.")
        if path.stat().st_size > MAX_FILE_BYTES:
            return fail("The file is larger than 20 MB.")
        if suffix == ".pdf":
            return _read_pdf(path)
        if suffix == ".docx":
            return _read_docx(path)
        if suffix in TEXTUTIL_FORMATS:
            return _read_with_textutil(path, kind)
        if suffix == ".tex":
            return _read_latex(path)
        raw = decode_text(path.read_bytes())
        return DocumentText(raw.replace("\x00", ""), kind, None)
    except Exception as error:  # a damaged file must not crash; only the error's type is kept
        why = f"The file could not be read ({type(error).__name__})."
        if suffix == ".pdf":
            why += " It may be damaged or need a password: save a copy without one."
        return fail(why)


def _page_list(numbers: list[int]) -> str:
    """Write page numbers for a message: "page 2", "pages 2 and 3", "pages 1, 2 and 4"."""
    if len(numbers) == 1:
        return f"page {numbers[0]}"
    return f"pages {', '.join(map(str, numbers[:-1]))} and {numbers[-1]}"


def _scanned_message(numbers: list[int]) -> str:
    """Say which pages were skipped as scanned."""
    verb = "looks scanned and was" if len(numbers) == 1 else "look scanned and were"
    return f"{_page_list(numbers).capitalize()} {verb} skipped (no text layer)."


#: Accents that stand alone, and the mark each puts on the letter behind it.
_ALONE = {
    "\u00b4": "\u0301", "\u00a8": "\u0308", "\u02c6": "\u0302", "\u02dc": "\u0303",
    "\u02c7": "\u030c", "\u02d8": "\u0306", "\u02d9": "\u0307", "\u02da": "\u030a",
    "\u02dd": "\u030b", "`": "\u0300",
}  # fmt: skip
_ACCENT_ALONE = re.compile(
    r"((?<=[^\W\d_])`(?=[^\W\d_])"  # not "`pandas` and"
    # Nor one typed for an apostrophe: "Bachelor\u00b4s", "I\u00b4m", "students\u00b4 club".
    r"|\u00b4(?![sm]\b)(?!(?<=s\u00b4) [A-Za-z]{2})"
    r"|[\u00a8\u02c6\u02dc\u02c7\u02d8\u02d9\u02da\u02dd])[ ]?([A-Za-z\u0131])"
)


def _join_accents(text: str) -> str:
    """Put an accent on its letter: LaTeX without T1 fonts draws the two apart (CH-385).

    A name in two pieces wasn't found, so it was sent to the model.
    """

    def joined(found: re.Match[str]) -> str:
        letter = "i" if found[2] == "\u0131" else found[2]
        whole = unicodedata.normalize("NFC", letter + _ALONE[found[1]])
        return whole if len(whole) == 1 else found[0]

    # A cedilla is drawn after its letter: "Franc\u00b8ois".
    text = re.sub(
        "([CcSsTt])[ ]?\u00b8", lambda m: unicodedata.normalize("NFC", m[1] + "\u0327"), text
    )
    return _ACCENT_ALONE.sub(joined, text)


def _join_hyphens(text: str) -> str:
    """Join words that a PDF splits over two lines, which PDFium marks with U+FFFE (CH-316).

    "pipe-/lines" is one word. Beside a capital or a digit the hyphen is real: "Smith-/Jones",
    "B2B-/focused", "GPT-/4".
    """
    mark = "[\ufffe\x02]"
    text = re.sub(rf"(?<=[A-Z0-9]){mark}\s*|{mark}\s*(?=[A-Z0-9])", "-", text)
    return re.sub(rf"{mark}\s*", "", text)


def _read_pdf(path: Path) -> DocumentText:
    """Extract the text layer of a PDF, page by page.

    A page with almost no text is scanned (an image). If every page is, nothing is returned; if only
    some are, the text pages are returned and the problem names the skipped ones (CH-118).
    """
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(str(path))
    try:
        pages = len(pdf)
        parts: list[str] = []
        for index in range(pages):
            page = pdf[index]
            textpage = page.get_textpage()
            parts.append(reordered(textpage) or textpage.get_text_range())
            textpage.close()
            page.close()
    finally:
        pdf.close()
    parts = [_join_accents(_join_hyphens(part)) for part in parts]
    cleaned = ["\n".join(" ".join(line.split()) for line in part.splitlines()) for part in parts]
    scanned = [
        number
        for number, text in enumerate(cleaned, start=1)
        if len(text.replace("\n", "")) < SCANNED_CHARS_PER_PAGE
    ]
    if pages and len(scanned) == pages:
        return DocumentText(
            "",
            "pdf",
            pages,
            ("This PDF looks scanned (no text layer): it needs text recognition.",),
        )
    text = "\n".join(
        t for number, t in enumerate(cleaned, start=1) if number not in scanned
    ).strip()
    problems = (_scanned_message(scanned),) if scanned else ()
    return DocumentText(text, "pdf", pages, problems)


_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"


#: What a paragraph's pieces read as. Anything else (images, field codes, deleted text) is skipped.
_BREAKS = {"tab": "\t", "ptab": "\t", "br": "\n", "cr": "\n", "noBreakHyphen": "-"}


def _within(element: Any, *names: str) -> bool:
    """Say whether `element` is inside one of the Word elements called `names`."""
    return any(a.tag in {f"{{{_W}}}{name}" for name in names} for a in element.iterancestors())


def _nearest(element: Any, *names: str) -> Any:
    """Return the closest element around `element` that is called one of `names`, or None."""
    wanted = {f"{{{_W}}}{name}" for name in names}
    return next((a for a in element.iterancestors() if a.tag in wanted), None)


def _is_prompt(element: Any) -> bool:
    """Say whether `element` is in a fill-in field that still shows its prompt ("[Job Title]")."""
    field = _nearest(element, "sdt")
    while field is not None:
        if field.find(f"{{{_W}}}sdtPr/{{{_W}}}showingPlcHdr") is not None:
            return True
        field = _nearest(field, "sdt")
    return False


def _paragraph_text(paragraph: Any) -> str:
    """Return a paragraph's text, with filled-in fields and tracked insertions (CH-270).

    `python-docx` leaves both out. Text boxes anchored in the paragraph are read on their own, and
    the old place of text that was moved with tracking on is skipped.
    """
    parts = []
    for piece in paragraph.iter():
        if not isinstance(piece.tag, str) or _nearest(piece, "p") is not paragraph:
            continue
        name = piece.tag.removeprefix(f"{{{_W}}}")
        if name == "t" and not _within(piece, "moveFrom") and not _is_prompt(piece):
            parts.append(piece.text or "")
        elif name in _BREAKS and not _within(piece, "tabs"):  # "tabs" sets where the stops are
            parts.append(_BREAKS[name])
    return "".join(parts)


def _cell_text(cell: Any) -> str:
    """Return the text of a table cell's own paragraphs (not of tables inside it)."""
    return " ".join(
        _paragraph_text(p)
        for p in cell.iter(f"{{{_W}}}p")
        if _nearest(p, "tc", "txbxContent") is cell
    )


def _table_lines(table: Any) -> list[str]:
    """Return a table's rows as "cell | cell" lines, then the rows of tables nested in its cells."""
    lines: list[str] = []
    above: dict[int, str] = {}  # what each column last said, for cells merged down over rows
    for row in table.iter(f"{{{_W}}}tr"):
        if _nearest(row, "tbl", "txbxContent") is not table:
            continue
        cells, column = [], 0
        for cell in row.iter(f"{{{_W}}}tc"):
            if _nearest(cell, "tr") is not row:
                continue
            merged = cell.find(f"{{{_W}}}tcPr/{{{_W}}}vMerge")
            if merged is None or merged.get(f"{{{_W}}}val") == "restart":
                above[column] = _cell_text(cell)
            cells.append(above.get(column, ""))
            span = cell.find(f"{{{_W}}}tcPr/{{{_W}}}gridSpan")
            width = "1" if span is None else span.get(f"{{{_W}}}val", "1")
            column += int(width) if width.isdigit() else 1
        lines.append(" | ".join(cells))
    for inner in table.iter(f"{{{_W}}}tbl"):
        if inner is not table and _nearest(inner, "tbl", "txbxContent") is table:
            lines.extend(_table_lines(inner))
    return lines


def _text_box_lines(body: Any) -> list[str]:
    """Return the paragraphs inside text boxes (some resume templates keep skills there).

    Word stores each text box twice (a modern copy and a `Fallback` copy); the fallback is skipped.
    Headers and footers are not read: they are usually contact details.
    """
    lines = []
    for box in body.iter(f"{{{_W}}}txbxContent"):
        if any(a.tag == f"{{{_MC}}}Fallback" for a in box.iterancestors()):
            continue
        lines += [_paragraph_text(p) for p in box.iter(f"{{{_W}}}p")]
    return lines


def _read_docx(path: Path) -> DocumentText:
    """Extract paragraphs, table cells (nested tables too), and text boxes from a Word file."""
    import docx

    with zipfile.ZipFile(path) as packed:  # a small file can unpack to gigabytes
        sizes = {item.filename: item.file_size for item in packed.infolist()}
    if sum(sizes.values()) > MAX_UNPACKED or sizes.get("word/document.xml", 0) > MAX_DOCX_TEXT:
        return DocumentText(
            "", "docx", None, ("The file is too large once opened. Save it as PDF and use that.",)
        )
    body = docx.Document(str(path)).element.body
    lines = []
    for part in body.iter(f"{{{_W}}}p", f"{{{_W}}}tbl"):  # in order: a table belongs to its heading
        if _nearest(part, "tbl", "txbxContent") is None:
            is_table = part.tag == f"{{{_W}}}tbl"
            lines.extend(_table_lines(part) if is_table else [_paragraph_text(part)])
    lines.extend(_text_box_lines(body))
    text = "\n".join(" ".join(line.split()) for line in lines if line.strip())
    return DocumentText(text, "docx", None)


def _read_with_textutil(path: Path, kind: str) -> DocumentText:
    """Convert .doc, .rtf, or .odt with macOS's `textutil`."""
    if sys.platform != "darwin":
        return DocumentText(
            "",
            kind,
            None,
            (f".{kind} files can only be read on a Mac (save it as .docx or PDF instead).",),
        )
    done = subprocess.run(
        ["textutil", "-convert", "txt", "-stdout", str(path)],
        capture_output=True,
        timeout=60,
        check=False,
    )
    if done.returncode != 0:
        return DocumentText(
            "", kind, None, (f"textutil could not read the file (exit {done.returncode}).",)
        )
    text = done.stdout.decode("utf-8", errors="replace").replace("\x00", "")
    return DocumentText(
        "\n".join(" ".join(row.split()) for row in text.splitlines() if row.strip()), kind, None
    )
