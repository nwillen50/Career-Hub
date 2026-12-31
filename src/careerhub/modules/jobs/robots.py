"""Read robots.txt the way its standard (RFC 9309) says, so a page a site forbids is never fetched.

Python's own reader takes some files that forbid a page for ones that allow it: one that starts with
a byte-order mark, has an empty line after "User-agent", uses "*" inside a path, or names a group
twice (CH-357). Here every group for a program is put together, the longest matching rule wins, and
"Allow" wins a tie. Matching takes time in proportion to the text, whatever the file holds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit


@dataclass(frozen=True)
class Robots:
    """The rules of one site for one program: (path pattern, whether it allows)."""

    rules: tuple[tuple[str, bool], ...] = ()

    def allows(self, url: str) -> bool:
        """Say whether `url` may be fetched."""
        parts = urlsplit(url)
        path = _same_spelling((parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
        found = [(len(pattern), allow) for pattern, allow in self.rules if _matches(pattern, path)]
        return max(found, default=(0, True))[1]  # the longest; True is more than False


def parse_robots(text: str, program: str) -> Robots:
    """Return the rules of `text` for `program`, or those for "*" if it isn't named."""
    groups: dict[str, list[tuple[str, bool]]] = {}
    names: list[str] = []
    in_rules = False
    for line in re.split(r"\r\n|\r|\n", text.lstrip("\ufeff")):
        key, colon, value = line.partition("#")[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if not colon:
            continue
        if key == "user-agent":
            if in_rules:
                names, in_rules = [], False
            names.append(value.split("/")[0].strip().lower())
            groups.setdefault(names[-1], [])
        elif key in ("allow", "disallow"):
            in_rules = True
            if value:  # an empty "Disallow:" forbids nothing
                for name in names:
                    groups[name].append((_same_spelling(value), key == "allow"))
    return Robots(tuple(groups.get(program.lower(), groups.get("*", []))))


def _same_spelling(path: str) -> str:
    """Spell a path one way: "%7Ejane" and "~jane" are the same."""
    return quote(unquote(path), safe="/?&=*$:;,+@!~'()[]")


def _matches(pattern: str, path: str) -> bool:
    """Say whether a pattern fits the start of `path`: "*" is any text, a last "$" the end."""
    whole = pattern.endswith("$")
    pieces = pattern.removesuffix("$").split("*")
    if not path.startswith(pieces[0]):
        return False
    at = len(pieces[0])
    for piece in pieces[1:-1]:
        at = path.find(piece, at)
        if at < 0:
            return False
        at += len(piece)
    if len(pieces) == 1:
        return not whole or at == len(path)
    if whole:
        return path.endswith(pieces[-1]) and len(path) - len(pieces[-1]) >= at
    return path.find(pieces[-1], at) >= 0
