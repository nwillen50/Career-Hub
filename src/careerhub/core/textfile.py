"""Read text files that other programs saved, whatever encoding they used (CH-230)."""

from __future__ import annotations


def decode_text(data: bytes) -> str:
    """Decode a text file: UTF-32 or UTF-16 (Excel's "Unicode Text"), UTF-8, then Windows-1252.

    It never fails, and never swaps letters for a placeholder: a name with a damaged letter would
    not be recognized, and so not removed, before the text reaches a model.
    """
    if data[:4] in (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff"):
        try:
            return data.decode("utf-32")
        except UnicodeDecodeError:
            pass
    if data[:2] in (b"\xff\xfe", b"\xfe\xff") or (
        len(data) > 3 and data[1:2] == b"\x00" != data[:1]
    ):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")
