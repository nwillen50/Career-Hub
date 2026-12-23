"""Read text files that other programs saved, whatever encoding they used (CH-230)."""

from __future__ import annotations

import codecs
import re

#: A letter written as several bytes in UTF-8, such as "\u00e9" in "Jos\u00e9".
_UTF8_LETTER = re.compile(
    rb"[\xc2-\xdf][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}|[\xf0-\xf4][\x80-\xbf]{3}"
)


def _bad_bytes_as_windows(error: UnicodeError) -> tuple[str, int]:
    """Read only the bytes that aren't UTF-8 as Windows-1252, and go on after them."""
    assert isinstance(error, UnicodeDecodeError)
    bad = error.object[error.start : error.end]
    return bad.decode("cp1252", errors="replace"), error.end


codecs.register_error("careerhub_windows", _bad_bytes_as_windows)


def decode_text(data: bytes) -> str:
    """Decode a text file: UTF-32 or UTF-16 (Excel's "Unicode Text"), UTF-8, then Windows-1252.

    It never fails. A UTF-8 file with a few bad bytes is still read as UTF-8: reading all of it in
    another encoding would turn "Jos\u00e9" into "Jos\u00c3\u00a9", which would not be recognized as
    the user's name, and so not removed, before the text reaches a model.
    """
    if data[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"):
        return data[: len(data) // 4 * 4].decode("utf-32", errors="replace")
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data[: len(data) // 2 * 2].decode("utf-16", errors="replace")
    if len(data) > 3 and data[1:2] == b"\x00" != data[:1]:  # UTF-16 without its mark
        return data[: len(data) // 2 * 2].decode("utf-16-le", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    # In Windows-1252 text, bytes that happen to spell a UTF-8 letter are very rare.
    letters = len(_UTF8_LETTER.findall(data))
    stray = sum(byte >= 0x80 for byte in _UTF8_LETTER.sub(b"", data))
    if letters >= stray:
        return data.decode("utf-8-sig", errors="careerhub_windows")
    try:
        return data.decode("cp1252")
    except UnicodeDecodeError:
        return data.decode("latin-1")
