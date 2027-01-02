"""Text a model wrote, as plain words: its Markdown marks are left out when it is shown (CH-367).

Models write "**Field**: robotics" though nobody asked for it. This is done for the page only: the
saved text stays as it was, and nothing is read or scored again. Only marks that come in pairs go,
so "C*", "snake_case" and "5 * 3" stay.
"""

from __future__ import annotations

import re

_LINK = re.compile(r"\[([^\]\n]{1,200})\]\(https?://[^)\s]{1,500}\)")
_BOLD = re.compile(r"\*\*(?=\S)([^*\n]{1,500}?)(?<=\S)\*\*")
_ITALIC = re.compile(r"(?<![\w*])\*(?=[^\s*])([^*\n]{1,500}?)(?<=[^\s*])\*(?![\w*])")
_CODE = re.compile(r"`([^`\n]{1,500})`")
_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+", re.MULTILINE)
#: A full stop after one of these ends no sentence: "B.S.", "U.S.", "Ph.D.", "Acme Inc.", "vs."
_ABBREVIATION = re.compile(
    r"(?:\b(?:[A-Za-z]\.)+[A-Za-z]|\b(?:Ph\.D|M\.Eng|B\.Eng|Inc|Corp|Co|Ltd|St|Dr|Mr|Mrs|Ms|Prof|vs|approx"
    r"|Sr|Jr|No|Dept|Univ|[A-Z]))$"
)


def plain(text: str) -> str:
    """Return `text` without paired Markdown marks."""
    for pattern in (_LINK, _BOLD, _ITALIC, _CODE):
        text = pattern.sub(r"\1", text)
    return _HEADING.sub("", text)


def first_sentence(text: str) -> str:
    """Return the first sentence of `text`, or more when it isn't sure where that ends.

    "Your B.S. in Physics fits the optics work." doesn't end at "B.S.".
    """
    text = text.strip()
    for found in re.finditer(r"[.!?](?=\s|$)", text):
        before = text[max(found.start() - 20, 0) : found.start()]
        if found[0] != "." or not _ABBREVIATION.search(before):
            return text[: found.end()]
    return text
