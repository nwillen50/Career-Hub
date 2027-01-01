"""The names of other people, and the ways one name is written (CH-308, CH-313).

A contact's name stays on this Mac. LinkedIn stores "Dr. Robert 'Bob' Smith-Jones, MBA"; a question
says "Bob Smith". `name_pairs` turns the stored name into every first and last name it could go by,
and `remove_people` replaces those, and a first name alone where the sentence is about a person.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from functools import lru_cache

from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.models import Company, Person
from careerhub.core.people import names_before
from careerhub.llm.types import LLMRequest
from careerhub.profile.redact import (
    Hide,
    normalize,
    plain_word,
    plain_words,
    remove_first_and_last,
    remove_in_a_row,
)

#: What LinkedIn names carry before or after the name itself.
_TITLES = frozenset(
    "dr prof mr mrs ms jr sr ii iii iv mba phd md jd mph rn cpa cfa pmp esq pe msc bsc".split()
)
#: The titles that come before a name.
_COURTESY = frozenset("dr prof mr mrs ms".split())
#: Small words inside a last name: "Ana de la Cruz" is never called "Ana de".
_PARTICLES = frozenset("de la del der den van von da di du dos das bin ibn al el le y e".split())
#: What stands after a name and a comma in a list, and is no first name: "Di Lee, Recruiter".
_NO_FIRST_NAME = frozenset(
    "recruiter recruiting engineer engineering manager management analyst analytics scientist "
    "science professor lecturer teacher director founder cofounder ceo cto coo cfo partner "
    "associate assistant consultant consulting designer design developer lead head president vice "
    "chief officer student intern team hiring talent people hr sales marketing product project "
    "program software hardware data research researcher investment finance financial operations "
    "business law legal attorney lawyer counsel doctor nurse editor writer architect specialist "
    "coordinator advisor adviser owner staff senior junior principal new york city university "
    "college school department".split()
)
_QUOTED = re.compile(r"[(\"\u201c\u2018']\s*([^\W\d_]{2,20})\s*[)\"\u201d\u2019'](?!\w)")
#: First names that are everyday words, so a sentence must show that a person is meant.
_WORDS_TOO = frozenset(
    "will mark grace chase hope faith joy rich art bill rob pat drew dawn frank ernest grant max "
    "miles page chance summer autumn rose lily ivy ray jean".split()
)
_MONTHS = frozenset("may june april august".split())
#: Months only beside a number or a word of time: "Jan 15", "closes in Jan", but not "ask Jan".
_SHORT_MONTHS = frozenset(("jan", "jun"))
_BEFORE_A_MONTH = re.compile(
    r"\b(?:in|by|since|until|till|before|after|early|mid|late)[\s-]+$", re.IGNORECASE
)
#: What a person does. Only these also tell the name May from the month.
_ACTS = (
    r"said|says|told|tells|referred|refers|mentioned|mentions|introduced|knows|works|worked"
    r"|thinks|recommended|offered|replied|emailed|messaged|called|asked"
)
#: What is only done to a person: "ask priya", "email Austin".
_SPOKEN_TO = re.compile(r"(?:ask|asked|tell|told|email|message|messaged|thank)\s", re.IGNORECASE)
#: Only a capital letter tells "Is Grace a good referral?" from "is grace period pay normal?".
_WEAK = re.compile(r"(?:is|was|about|through|via)\s", re.IGNORECASE)
#: Never a name, so "How is Grace doing?" is read as "is Grace", not as a person called How.
_NO_NAME = r"(?!(?:how|who|what|why|where|when|and|or|is|was|about|through|via)\b)"
_PERSON = re.compile(
    rf"(?P<before>\b(?:ask|asked|tell|told|email|message|messaged|call|met|meet|thank|contact"
    rf"|with|from|(?:talk|talked|speak|spoke|write|wrote|out) to|know|does|did|has|can|should"
    rf"|is|was|about|through|via)\s+)?(?<![\w@]){_NO_NAME}(?P<name>[^\W\d_][\w'\u2019-]*?)"
    rf"(?P<after>['\u2019]s\b|\s+(?:{_ACTS})\b|\s+(?:is|was)\b)?(?![\w'\u2019-])",
    re.IGNORECASE,
)


#: First names that are also cities or programming languages: "experience with Ruby".
_PLACES_TOO = frozenset(
    "austin charlotte madison paris phoenix jordan london dallas houston jackson lincoln savannah "
    "florence sydney chelsea brooklyn israel india georgia virginia carolina dakota santiago "
    "victoria milan vienna verona boston denver raleigh aurora orlando troy cleveland trenton "
    "camden irving helena ruby julia swift pascal ada".split()
)


#: The words before a name that make it a longer one, also at the start of a sentence.
_LONGER = re.compile(r"(?:San|Santa|Santo|St\.?|Saint|Fort|Los|Las|El|Booz|[A-Z]{2,}|J\.P\.)\s+")


def _inside_a_longer_name(text: str, start: int, end: int, joined: bool = False) -> bool:
    """Say whether the word at `start` is part of a place or company: "San Francisco", "JP Morgan".

    Then a capitalized word stands before it. The first word of a sentence doesn't count, unless it
    is one that such names begin with: "Should Priya refer me?" `joined` says that an "&" beside it
    joins two contacts, not a company's name.
    """
    if re.match(r"\s+&\s", text[end : end + 5]) or re.search(
        r"&\s+$", text[max(0, start - 5) : start]
    ):
        return not joined  # "Johnson & Johnson"
    before = re.search(r"(?:^|(?<=[\s(\"]))[A-Z][\w.'-]*\s+$", text[max(0, start - 40) : start])
    if before is None or before[0].rstrip()[-1] in "?!":
        return False
    if _LONGER.fullmatch(before[0]):
        return True
    earlier = text[: start - len(before[0])].rstrip()
    word = before[0].strip()
    return bool(earlier) and earlier[-1] not in '.?!:;"' and word != "I" and not word.endswith(".")


def _joined(text: str, found: re.Match[str], firsts: set[str]) -> bool:
    """Say whether "&" joins two different contacts: "Priya & Tomasz"."""
    after = re.match(r"\s+&\s+(\w+)", text[found.end("name") :])
    before = re.search(r"(\w+)\s+&\s+$", text[: found.start("name")])
    other = after or before
    name = plain_word(found["name"])
    return other is not None and plain_word(other[1]) in firsts - {name}


def _is_title(word: str) -> bool:
    """Say whether a word of a stored name is a title or a degree ("MBA", "Ph.D."), or no word."""
    return word.replace(".", "").lower() in _TITLES or not re.search(r"\w", word)


def _words(name: str) -> tuple[list[str], list[str]]:
    """Return the words of a stored name in order, and its nicknames ("Bob")."""
    name = normalize(name)
    nicknames = [n for n in _QUOTED.findall(name) if not n.isupper()]
    name = re.sub(
        r"\(.*?\)|(?<!\w)[\"\u201c'\u2018][^\"\u201d'\u2019]{1,30}[\"\u201d'\u2019]", " ", name
    )
    name = re.split(r"\s*\|\s*|\s+[-\u2013\u2014]\s+", name.strip())[0]
    left, _, right = name.partition(",")
    first = right.split()[0] if right.split() else ""
    if len(left.split()) == 1 and first and not _is_title(first):
        name = f"{right} {left}"  # "Smith, John"
    else:
        name = left
    plain = [w for w in name.split() if "/" not in w and w.strip(".").lower() not in _COURTESY]
    # The first word is a name even in capitals: "J.D. Example MBA".
    kept = [w for i, w in enumerate(plain) if i == 0 or not _is_title(w)]
    return kept, nicknames


def is_unlike_a_word(name: str) -> bool:
    """Say whether a name can go wherever it stands: a username with a digit, or Chinese letters."""
    one = name.strip()
    return bool(one) and " " not in one and (any(c.isdigit() for c in one) or min(one) >= "\u2e80")


def _joined_names(name: str) -> list[str]:
    """Return the ways a name in Chinese, Japanese or Korean letters is written without a space.

    LinkedIn gives the first name first, a resume the last name, with nothing between
    them. One letter alone is left out: it is part of too many words.
    """
    # Without a title, such as "(...)" or "| ...": `_words` leaves those out.
    parts = re.findall("[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff]+", " ".join(_words(name)[0]))
    both = ["".join(parts), "".join(reversed(parts))]
    return [whole for whole in dict.fromkeys(both) if len(whole) > 1]


def name_pairs(name: str) -> list[tuple[str, str]]:
    """Return each (first, last) name `name` may go by, the longest first and without repeats."""
    words, nicknames = _words(name)
    lasts: list[str] = []
    for word in reversed(words[1:]):  # the longest name first: "Maria Garcia Lopez"
        parts = [word, *(word.split("-") if "-" in word else [])]
        # The last word is the last name, also when it is short: "Anh Tran Le", "Priya K."
        lasts += [
            p.strip(".") if len(p) < 3 else p
            for p in parts
            if word is words[-1] or (len(p.strip(".")) > 1 and p.lower() not in _PARTICLES)
        ]
    firsts = [*words[:1], *nicknames]
    if words and "-" in words[0]:
        firsts.append(words[0].split("-")[0])
    return list(dict.fromkeys((f, last) for f in firsts for last in lasts if f != last))


def _can_be_first_name(text: str) -> bool:
    """Say whether what follows a comma can be a first name, and is no title, job or place."""
    words = text.split(",")[0].split()
    return (
        0 < len(words) < 3
        and all(word[0].isupper() and not word[1:].isupper() or len(word) == 1 for word in words)
        and not any(_is_title(word) or word.lower() in _NO_FIRST_NAME for word in words)
    )


@dataclass
class People:
    """The people whose names stay here, prepared once for a text."""

    pairs: list[tuple[str, str]] = field(default_factory=list)
    #: Every word of each longer name: "Ana de la Cruz".
    whole: list[tuple[str, ...]] = field(default_factory=list)
    #: Names in Chinese, Japanese or Korean letters, which stand without spaces (CH-363).
    joined: list[str] = field(default_factory=list)
    #: First names and nicknames, in lowercase without accents.
    firsts: set[str] = field(default_factory=set)

    @classmethod
    def named(cls, names: Iterable[str]) -> People:
        """Read stored names."""
        people = cls()
        for name in names:
            words, nicknames = _words(name)
            people.pairs += name_pairs(name)
            people.joined += _joined_names(name)
            # The import keeps "Garcia Lopez, Miguel", which looks like "Di Lee, Recruiter", as it
            # is. Here the other reading is tried too, or the name would be sent.
            left, _, right = normalize(name).partition(",")
            if len(left.split()) > 1 and _can_be_first_name(right):
                # As it is stored, before any part: else "Lopez, Miguel" goes and "Garcia" stays.
                *small, last = left.split()
                people.whole.append((*small, f"{last},", *right.split(",")[0].split()))
                turned = f"{right.split(',')[0]} {left}"
                # Only pairs that end in it: "Jane Smith, Software Engineer" has no Mr. Engineer.
                lasts = set(left.split())
                people.pairs[:0] = [pair for pair in name_pairs(turned) if pair[1] in lasts]
            if len(words) > 2:
                people.whole.append(tuple(words))
            people.firsts |= {plain_word(w) for w in [*words[:1], *nicknames] if len(w) > 1}
        return people


def remove_people(
    text: str,
    people: People,
    marker: str = "[contact]",
    firsts: bool = True,
    keep: str = "",
    companies: str = "",
) -> str:
    """Replace the people named in `text`: in full, and with `firsts` by first name alone.

    A first name that is also a word, a place or a month counts only where the words around it show
    a person ("ask Grace", "Grace said"). Any other counts wherever it has a capital letter ("Is
    Priya a good referral?"). `keep` lists names of companies and places, which win ("a role at
    Chase"). `companies` holds every word of the saved companies' names, which win only where
    nothing else shows a person: "How is Harvey?" may be about Harvey AI, "ask Harvey" is not.
    """
    text = normalize(text)
    # Thousands of contacts against one text: look at whole words before building a pattern.
    there = plain_words(text)
    for words in dict.fromkeys(people.whole):
        if all(plain_words(word) & there for word in words):
            text = remove_in_a_row(text, words, marker)
    for joined in dict.fromkeys(people.joined):
        if joined in text:
            text = text.replace(joined, marker)
    for first, last in dict.fromkeys(people.pairs):
        if plain_words(first) & there and plain_words(last) & there:
            text = remove_first_and_last(text, first, last, marker)
    if not firsts:
        return text
    kept, employers = plain_words(keep), plain_words(companies)

    def person(found: re.Match[str]) -> str:
        name, before, after = found["name"], found["before"] or "", found["after"] or ""
        word = plain_word(name)
        if word not in people.firsts or word in kept:
            return found[0]
        acts = re.fullmatch(rf"\s+(?:{_ACTS})", after, re.IGNORECASE) is not None
        spoken = before and not _WEAK.match(before)  # "ask Priya", not only "is Priya"
        # "Is Johnson & Johnson hiring?", but not "Is Priya & Marta's team hiring?"
        company = re.match(r"\s+&\s+[A-Z]\w*(?!['\u2019\w])", text[found.end("name") :])
        alone = not before or company
        if (
            alone
            and not (spoken or acts)
            and _inside_a_longer_name(
                text, found.start("name"), found.end("name"), _joined(text, found, people.firsts)
            )
        ):
            return found[0]
        shown = bool(after or spoken)
        # "Di" and "Bo" only where someone is spoken to: they are parts of too many other words.
        if len(word) < 3 and not (name.istitle() and (acts or _SPOKEN_TO.match(before))):
            return found[0]
        if not shown and word in employers:
            return found[0]
        if not (before or after) and word in _WORDS_TOO | _MONTHS | _PLACES_TOO:
            return found[0]
        if word in _SHORT_MONTHS and (
            re.match(r"\.?\s*[\d/]", text[found.end("name") :])
            or (not before and _BEFORE_A_MONTH.search(text[: found.start("name")]))
        ):
            return found[0]
        spoken_to = _SPOKEN_TO.match(before) is not None
        if word in _MONTHS and not (acts or after[1:] == "s"):
            return found[0]
        if word in _PLACES_TOO and not (acts or spoken_to):
            return found[0]
        everyday = word in _WORDS_TOO or not (acts or spoken_to)
        if everyday and not name[0].isupper():  # "contact dean of students"
            return found[0]
        if re.match(r"\s+(?!(?:I|OK)\b)[A-Z]", text[found.end("name") :]):  # "with Morgan Stanley"
            return found[0]
        return f"{before}{marker}{after}"

    return _PERSON.sub(person, text)


@lru_cache(maxsize=2)
def _people_named(names: tuple[str, ...]) -> People:
    """Read the contacts' names once, not again for each of a night's jobs."""
    return People.named(names)


def contact_remover(session: Session, firsts: bool = False) -> Hide:
    """Return a function that replaces the names of the user's contacts in a text.

    They stay on this Mac (PRD, privacy tiers). The contacts are read once, for any number of texts.

    Nothing is lost: the model is never given anything about a contact it could answer from. With
    `firsts`, a first name alone goes too where it can be a person's ("ask Priya").
    """
    saved = session.execute(select(Person.full_name, Person.notes)).all()
    names = [name for full, notes in saved for name in (full, *names_before(notes))]
    people = _people_named(tuple(names))
    if not people.pairs and not people.firsts:
        return str
    # A company called by one word ("Chase") is not the contact with that first name.
    firms = [name for name in session.scalars(select(Company.name)) if name.split()]
    keep, companies = " ".join(name.split()[-1] for name in firms), " ".join(firms)
    return lambda text: remove_people(text, people, firsts=firsts, keep=keep, companies=companies)


def without_contacts(session: Session, text: str, firsts: bool = True) -> str:
    """Replace the names of the user's contacts in one text that isn't the user's own."""
    return contact_remover(session, firsts)(text)


def request_without_contacts(session: Session, request: LLMRequest) -> LLMRequest:
    """Return `request` with contacts' full names removed from the whole prompt (CH-319).

    They may stand in what the user wrote (About, a rubric line) or in the resume's references.
    """
    return replace(request, prompt=without_contacts(session, request.prompt, firsts=False))
