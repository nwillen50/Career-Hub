"""Read text files that other programs saved, whatever encoding they used (CH-230)."""

from __future__ import annotations

import csv
import io
import re

#: One character as UTF-8 writes it in several bytes, or a single byte that isn't UTF-8.
_BYTES = re.compile(
    rb"[\xc2-\xdf][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}|[\xf0-\xf4][\x80-\xbf]{3}|[\x80-\xff]"
)
#: The start of a second Chinese, Japanese, or Korean character.
_MORE_CJK = re.compile(rb"[\xe3-\xed][\x80-\xbf]{2}")


def _is_coincidence(char: str, data: bytes, match: re.Match[bytes]) -> bool:
    """Say whether bytes that spell a UTF-8 character are more likely Windows-1252 text.

    In Windows-1252, "\u00c9" and a space that doesn't break look like the phonetic letter
    "\u0260", and "\u00e9" and two punctuation marks look like one Chinese character.
    """
    if "\u0250" <= char <= "\u02af":
        return True
    after_letter = data[match.start() - 1 : match.start()].isalpha()
    return "\u3000" <= char <= "\ud7ff" and after_letter and not _MORE_CJK.match(data, match.end())


def _windows(data: bytes) -> str:
    """Read bytes as Windows-1252; the five it leaves undefined become a placeholder."""
    return data.decode("cp1252", errors="replace")


def decode_text(data: bytes) -> str:
    """Decode a text file: UTF-32 or UTF-16 (Excel's "Unicode Text"), UTF-8, or Windows-1252.

    It never fails. UTF-8 and Windows-1252 are told apart character by character, not for the whole
    file, so a few stray bytes in one encoding don't garble the letters written in the other.
    """
    if data[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"):
        return data[: len(data) // 4 * 4].decode("utf-32", errors="replace")
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data[: len(data) // 2 * 2].decode("utf-16", errors="replace")
    if len(data) > 3 and data[1:2] == b"\x00" != data[:1]:  # UTF-16 without its mark
        return data[: len(data) // 2 * 2].decode("utf-16-le", errors="replace")
    data = data.removeprefix(b"\xef\xbb\xbf")
    parts: list[str] = []
    end = 0
    for match in _BYTES.finditer(data):
        found = match.group()
        try:
            char = found.decode("utf-8")
            if _is_coincidence(char, data, match):
                char = _windows(found)
        except UnicodeDecodeError:
            char = _windows(found)
        parts += (data[end : match.start()].decode("ascii"), char)
        end = match.end()
    return "".join(parts) + data[end:].decode("ascii")


def unclosed_quote(text: str, delimiter: str) -> int | None:
    """Return the line where a CSV text opens a quote that it never closes, or None (CH-351).

    The reader takes all that follows, thousands of rows, for the inside of one cell, and says
    nothing.
    """
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    began = 1
    try:
        for _ in reader:
            began = reader.line_num + 1
    except csv.Error as error:  # others, such as a quote inside a cell, lose nothing
        return began if "unexpected end of data" in str(error) else None
    return None
