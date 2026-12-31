"""Read robots.txt the way its standard (RFC 9309) says, so a page a site forbids is never fetched.

Python's own reader takes some files that forbid a page for ones that allow it: one that starts with
a byte-order mark, has an empty line after "User-agent", uses "*" inside a path, or names a group
twice (CH-357). Here every group for a program is put together, the longest matching rule wins, and
"Allow" wins a tie. Matching takes time in proportion to the text, whatever the file holds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote, urlsplit


@dataclass(frozen=True)
class Robots:
    """The rules of one site for one program: (path pattern, whether it allows)."""

    rules: tuple[tuple[str, bool], ...] = ()

    def allows(self, url: str) -> bool:
        """Say whether `url` may be fetched."""
        parts = urlsplit(url)
        path = _same_spelling((parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
        path = path.replace("*", "%2A").replace("$", "%24")  # here they are only characters
        found = [(len(pattern), allow) for pattern, allow in self.rules if _matches(pattern, path)]
        return max(found, default=(0, True))[1]  # the longest; True is more than False


def parse_robots(text: str, program: str) -> Robots:
    """Return the rules of `text` for `program`, or those for "*" if it isn't named."""
    ours: dict[str, list[tuple[str, bool]]] = {program.lower(): [], "*": []}
    named: set[str] = set()  # of those two, the ones this file has a group for
    group: set[str] = set()  # ...and the ones the rules being read are for
    in_rules = False
    for line in re.split(r"\r\n|\r|\n", text.lstrip("\ufeff")):
        key, colon, value = line.partition("#")[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if not colon:
            continue
        if key == "user-agent":
            if in_rules:
                group, in_rules = set(), False
            if (name := value.split("/")[0].strip().lower()) in ours:
                group.add(name)
                named.add(name)
        elif key in ("allow", "disallow"):
            in_rules = True
            if value and group:  # an empty "Disallow:" forbids nothing
                rule = (_same_spelling(value), key == "allow")
                for name in group:
                    ours[name].append(rule)
    return Robots(tuple(ours[program.lower() if program.lower() in named else "*"]))


_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
#: Characters that mean the same written out or as "%7E". Any other escape is a character of its own:
#: "%2F" is no "/", and "%2A" no wildcard.
_PLAIN = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


def _same_spelling(path: str) -> str:
    """Spell a path one way: "%7Ejane" is "~jane", and "caf\u00e9" is "caf%C3%A9"."""

    def escape(found: re.Match[str]) -> str:
        char = chr(int(found[1], 16))
        return char if char in _PLAIN else f"%{found[1].upper()}"

    return _ESCAPE.sub(escape, quote(path, safe="%/?&=*$:;,+@!~'()[]"))


def _matches(pattern: str, path: str) -> bool:
    """Say whether a pattern fits the start of `path`: "*" is any text, a last "$" the end."""
    whole = pattern.endswith("$")
    pieces = pattern.removesuffix("$").replace("$", "%24").split("*")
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
