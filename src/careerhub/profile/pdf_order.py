"""Puts a PDF page's text in the order a person reads it, where we can tell (CH-387).

PDFium gives text in the order it was drawn. Most programs draw in reading order, and then nothing
here applies. Two kinds of page go wrong, and each is recognized by what stands where:

- **Dates drawn first.** A browser's "Save as PDF" draws what floats to the right before the text
  beside it: all dates, then all jobs. Here each date goes back to the end of its own line.
- **Two columns drawn row by row.** A transcript with two terms side by side reads as lines of both.
  Course codes and terms at two places in the same rows show it. The left column then comes first.

`reordered` returns None for every other page, so its text stays as it was.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

#: A page with more characters than this isn't looked at.
MAX_CHARS = 20_000
_COURSE = re.compile(r"[A-Z]{2,5}[ -]?\d{3,4}[A-Z]?\b")
_SEASON = r"(?:fall|autumn|winter|spring|summer)"
_TERM = re.compile(
    rf"\b{_SEASON}\b.{{0,12}}\b(?:19|20)?\d\d\b|\b(?:19|20)\d\d\s{{1,3}}{_SEASON}\b", re.I
)
#: The line under a term's courses, which belongs to it. Not "Cumulative GPA".
_TERM_TOTAL = re.compile(r"(?!cumul|overall)[^\n]{0,20}\bGPA\b", re.I)
_TIME = re.compile(r"\b(?:19|20)\d\d\b|\b(?:present|current|now|today)\b", re.I)
#: Codes that must stand side by side before two columns are believed.
_ENOUGH = 2


@dataclass
class Piece:
    """Text drawn in one go on one line, and where it stands (from the page's lower left corner)."""

    text: str
    left: float
    right: float
    bottom: float
    top: float

    def beside(self, other: Piece) -> bool:
        """Say whether both stand on the same line."""
        shared = min(self.top, other.top) - max(self.bottom, other.bottom)
        return shared > 0.5 * min(self.top - self.bottom, other.top - other.bottom)


def pieces(textpage: Any) -> list[Piece]:
    """Return the page's text in drawing order, cut at line ends, wide gaps and jumps."""
    count = textpage.count_chars()
    found: list[Piece] = []
    if count > MAX_CHARS:
        return found
    fresh = True
    space = ""
    before = 0.0  # where the last character began: those of a ligature ("ffi") share one place
    for index in range(count):
        char = textpage.get_text_range(index, 1)
        if not char:  # kerning between two letters
            continue
        if not char.strip():
            fresh, space = fresh or "\n" in char or "\r" in char, " "
            continue
        left, bottom, right, top = textpage.get_charbox(index, loose=True)
        last = found[-1] if found else None
        here = Piece(char, left, right, bottom, top)
        height = max(top - bottom, 1.0)
        if (
            fresh
            or last is None
            or not last.beside(here)
            or left - last.right >= height
            or left < before - height / 2
        ):
            found.append(here)
        else:
            last.text += space + char
            last.right = max(last.right, right)
        fresh, space, before = False, "", left
    return found


def reordered(textpage: Any) -> str | None:
    """Return the page's text in reading order, or None when it is fine, or we can't tell."""
    drawn = pieces(textpage)
    return _columns_apart(drawn) or _dates_beside(drawn)


def _lines(drawn: list[Piece]) -> list[list[Piece]]:
    """Return the pieces as lines from top to bottom, each from left to right."""
    lines: list[list[Piece]] = []
    for piece in sorted(drawn, key=lambda p: -p.top):
        if lines and lines[-1][0].beside(piece):
            lines[-1].append(piece)
        else:
            lines.append([piece])
    return [sorted(line, key=lambda p: p.left) for line in lines]


def _text(lines: list[list[Piece]]) -> str:
    return "\n".join(" ".join(piece.text for piece in line) for line in lines if line)


def _columns_apart(drawn: list[Piece]) -> str | None:
    """Return a page whose rows hold courses of two terms with the left term first.

    Each row of term headings begins a block of its own. What stands above, between and below the
    blocks keeps its lines, or a birth date would lose the label by which it is removed.
    """
    lines = _lines(drawn)
    when = {id(piece): number for number, piece in enumerate(drawn)}
    heads = [
        number
        for number, line in enumerate(lines)
        if sum(_TERM.search(piece.text) is not None for piece in line) == 2 and not _courses(line)
    ]
    out: list[list[Piece]] = []
    done = 0
    for head, end in pairwise([*heads, len(lines)]):
        block = _two_terms(lines[head:end], when)
        if block is not None:
            left, right = block
            out += [*lines[done:head], *left, *right]
            done = head + len(left)
    return _text([*out, *lines[done:]]) if done else None


def _courses(line: list[Piece]) -> list[Piece]:
    return [piece for piece in line if _COURSE.match(piece.text)]


def _two_terms(
    block: list[list[Piece]], when: dict[int, int]
) -> tuple[list[list[Piece]], list[list[Piece]]] | None:
    """Split the lines under two term headings into both terms, or return None if that isn't sure."""
    pairs = [codes for line in block if len(codes := _courses(line)) == 2]
    if len(pairs) < _ENOUGH:
        return None
    starts = [right.left for _, right in pairs]
    if max(starts) - min(starts) > 20:
        return None  # no column: codes at many places, such as a list of prerequisites
    if any(when[id(below[0])] < when[id(row[1])] for row, below in pairwise(pairs)):
        return None  # each term was drawn in one go, so it reads right already
    size = 1 + max(number for number, line in enumerate(block) if _courses(line))
    while size < len(block) and _TERM_TOTAL.match(block[size][0].text):
        size += 1
    middle = min(starts) - 2
    if any(piece.left < middle < piece.right for line in block[:size] for piece in line):
        return None  # a line runs through the gap
    left = [[piece for piece in line if piece.left < middle] for line in block[:size]]
    return left, [[piece for piece in line if piece.left >= middle] for line in block[:size]]


def _dates_beside(drawn: list[Piece]) -> str | None:
    """Return a page whose dates were drawn before the text they stand beside."""
    runs: list[list[Piece]] = []  # each was drawn from top to bottom
    for piece in drawn:
        if runs and piece.bottom <= runs[-1][-1].top:
            runs[-1].append(piece)
        else:
            runs.append([piece])
    lines: list[list[Piece]] = []
    moved = False
    for number, run in enumerate(runs):
        later = runs[number + 1] if number + 1 < len(runs) else []
        early = _stand_beside(run, later)
        lines += _drawn_lines(run[: len(run) - len(early)])
        for one, home in early:
            # The line this stands on is drawn next: put it behind what is there.
            later.insert(
                1 + max(n for n, p in enumerate(later) if p is home or p.beside(home)), one
            )
            moved = True
    return _text(lines) if moved else None


def _stand_beside(run: list[Piece], later: list[Piece]) -> list[tuple[Piece, Piece]]:
    """Return the last pieces of `run` that stand to the right of one in `later`, each with it.

    None at all unless they are several, end at the same margin, and at least half hold a year. The
    lines of a column on the right, such as a list of awards, begin at one place and end anywhere.
    """
    found: list[tuple[Piece, Piece]] = []
    for one in reversed(run):
        home = next((p for p in later if _same_line(p, one) and p.right <= one.left), None)
        if home is None or abs(one.right - run[-1].right) > 3:
            break
        found.insert(0, (one, home))
    if 0 < len(found) < len(run) and abs(run[-len(found) - 1].left - found[0][0].left) < 3:
        return []  # what was drawn before them begins at the same place: a column
    dated = sum(_TIME.search(one.text) is not None for one, _ in found)
    return found if len(found) >= _ENOUGH and dated * 2 >= len(found) else []


def _same_line(one: Piece, other: Piece) -> bool:
    """Say whether two pieces of about the same size stand on exactly one line."""
    return one.beside(other) and abs(one.bottom - other.bottom) < 3


def _drawn_lines(run: list[Piece]) -> list[list[Piece]]:
    """Return pieces as lines, in the order they were drawn."""
    lines: list[list[Piece]] = []
    for piece in run:
        if lines and lines[-1][-1].beside(piece) and piece.left >= lines[-1][-1].right - 1:
            lines[-1].append(piece)
        else:
            lines.append([piece])
    return lines
