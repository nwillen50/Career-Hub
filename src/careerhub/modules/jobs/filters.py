"""Hard filters: rule out jobs that break a constraint the user stated (build step 6).

Rules (all from `preferences.yaml`): excluded companies, excluded title words, allowed locations
(or remote), a minimum salary, and eligibility (degree level, graduation window, citizenship).
The design rule is **never drop a good job by mistake**:

- A job is rejected only when a fact we *have* breaks a rule. A fact we don't have (no location
  extracted, no salary listed) is recorded as `uncertain` and the job passes.
- Every rejection records its reason in plain English, so the user can see and dispute it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from careerhub.core.companies import names_of
from careerhub.core.models import Assessment, Job
from careerhub.core.names import company_key
from careerhub.modules.jobs.believable import (
    asks_for_class,
    believable_pay,
    believable_window,
    graduates_by_january,
    graduates_in_fall,
    graduates_in_spring,
    pays_other_money,
    states_year,
)
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.places import (
    CA_PROVINCES,
    COUNTRIES,
    US_STATES,
    Place,
    city_country,
    country_matches,
    drop_accents,
    join_places,
    may_be_in,
    names_no_place,
    parse_place,
    parse_places,
    place_key,
    state_code,
    state_of_city,
)
from careerhub.modules.jobs.store import stopped_sources
from careerhub.modules.jobs.visa import says_country, visa_flag
from careerhub.profile.eligibility import Eligibility, rank
from careerhub.profile.models import HardConstraints


@dataclass(frozen=True)
class FilterResult:
    """Whether a job passed, why not, and what couldn't be checked."""

    passed: bool
    reasons: list[str] = field(default_factory=list)
    uncertain: list[str] = field(default_factory=list)


#: One word of a title. "C++", "C#" and "F#" are words of their own, not a single letter.
_WORD = re.compile(r"(?<![a-z0-9])(?:c\+\+|[cf]#)|[a-z0-9]+")
#: Punctuation that ends a phrase: "Data (Entry Level)" does not say "data entry".
#: A dash with a space on either side, a long dash, a slash, and letters `_words` can't read count
#: too (CH-228). A break too many only turns a rejection into a flag, which is the safe direction.
_PHRASE_BREAK = re.compile(
    r"[,;:|/()\[\]\u2014\u2022\u00b7\u3001\uff08\uff09\uff0c\uff0f]"
    r"|\s[-\u2013]|[-\u2013]\s"
    r"|[^\W\d_a-zA-Z\u00c0-\u024f\u0259\u1e00-\u1eff]+"
)
#: Titles are cut at 500 characters when stored; anything longer is not a real title.
_TITLE_LIMIT = 1000
#: Separators between entries when someone writes a list as one entry ("senior, staff").
_ENTRY_BREAK = re.compile(r"[,;|\n\u3001]|\s/\s")


def _words(text: str) -> list[str]:
    """Return the words of `text` in order, lowercase and without accents (Latin letters only)."""
    plain = drop_accents(text).replace("\u266f", "#")  # the sharp sign, as in C#
    return _WORD.findall(plain.replace("&", " and ").replace("\uff06", " and "))


def _has_other_script(text: str) -> bool:
    """Say whether `text` has letters `_words` can't read, such as Japanese."""
    return any(ch.isalpha() and not ch.isascii() for ch in drop_accents(text))


def _contains(words: list[str], allowed: list[set[str]]) -> list[str] | None:
    """Return the first run of `words` whose every word is in the matching `allowed` set."""
    for start in range(len(words) - len(allowed) + 1):
        if all(words[start + i] in forms for i, forms in enumerate(allowed)):
            return words[start : start + len(allowed)]
    return None


#: Endings that still mean the same word: "intern" matches "interns" and "internship", but
#: "internal" is a different word.
_SUFFIXES = ("s", "es", "ed", "ing", "ship", "ships")
#: Short forms and what they stand for (both directions are checked).
ABBREVIATIONS = {
    "sr": "senior",
    "jr": "junior",
    "mgr": "manager",
    "eng": "engineer",
    "swe": "software engineer",
}
#: Names for the same metro area. A wanted place in a group matches a job in any of its names.
BUILT_IN_PLACES = (
    ("new york", "nyc", "new york city", "manhattan", "brooklyn", "queens", "bronx",
     "staten island", "long island city", "astoria ny", "flushing ny", "jamaica ny", "ny ny"),
    ("san francisco", "sf", "bay area", "south san francisco", "san francisco bay area",
     "sf bay area"),
    ("bangalore", "bengaluru"), ("munich", "munchen", "muenchen"), ("zurich", "zuerich"),
    ("los angeles", "la"),
    ("washington", "dc", "washington dc"),
    # With the state, because Cambridge is also in England and Somerville also in New Jersey.
    (
        "boston", "greater boston", "greater boston area", "boston area",
        "cambridge ma", "cambridge mass", "cambridge massachusetts",
        "somerville ma", "somerville mass", "somerville massachusetts",
        "charlestown ma", "roxbury ma", "west roxbury ma", "mattapan ma", "roslindale ma",
        "hyde park ma", "allston ma", "dorchester ma", "brighton ma", "jamaica plain ma",
        "brookline ma", "brookline mass", "brookline massachusetts",
    ),
)  # fmt: skip
#: Towns that count as Boston, which other states have too.
_BESIDE_BOSTON = ("cambridge", "somerville", "brookline")
#: A title that says the job is remote, but not "Remote Sensing Engineer".
_REMOTE_TITLE = re.compile(
    r"(?<!\bnot )(?<!\bno )(?<!\bnon[ -])\b(?:remote\b"
    r"(?![ -](?:site|sens|control|monitor|operat|access|desktop|support|pilot|vehicle))"
    r"|work from home\b)",
    re.I,
)
#: Places that name no place ("Multiple locations"), so they can't be outside yours.
_VAGUE = re.compile(r"\b(?:multiple|various|several|flexible|nationwide|distributed|tbd)\b", re.I)
#: Cities in New York State that aren't in New York City. In "SoHo, New York" the first part isn't
#: one of them, so a model reads the posting before the place rules it out (CH-304).
_UPSTATE = frozenset({
    "albany", "armonk", "binghamton", "buffalo", "corning", "garden city", "hauppauge", "ithaca",
    "melville", "new rochelle", "niagara falls", "poughkeepsie", "rochester", "rye",
    "saratoga springs", "schenectady", "stony brook", "syracuse", "tarrytown", "troy", "utica",
    "white plains", "yonkers",
})  # fmt: skip
#: An office or a part of a country, with no city: "Headquarters, United States".
_NO_CITY = re.compile(
    r"(?:the )?(?:hq|headquarters|(?:any|all|main|head|corporate)(?: us)? offices?|new england"
    r"|(?:northern|southern) california|washington state|england"
    r"|(?:us )?(?:(?:north|south|mid)?(?:east|west)|north|south|central|midwest)(?: coast)?)"
)
_REMOTE_LISTED = re.compile(r"\b(?:remote|work from home|anywhere)\b", re.I)
#: "Member of Technical Staff" is what many startups call every engineer, new graduates too.
_TECHNICAL_STAFF = ["technical", "staff"]


#: Levels a title may offer side by side: "Intern/New Grad", "Engineer I/II", "Junior to Senior".
_EARLY = (
    r"(?:(?:new|recent|university|college)[ -](?:college[ -])?grad(?:uate)?s?|entry[ -]level"
    r"|early[ -]career|associate|junior|jr\.?|intern(?:ship)?s?|graduate|entry|i|1)"
)
_LEVEL = rf"(?:{_EARLY}|mid(?:[ -]level)?|senior|sr\.?|staff|principal|lead|i{{2,3}}|iv|[2-4])"
#: A comma or a spaced dash joins levels too, but "Intern, Associate Programs" and "Intern, 1 year"
#: say what the internship is. Numbers are joined only to numbers ("Engineer 1, 2, 3").
_JOINED = (
    r"(?:\s*[/&+|]\s*|,?\s+(?:or|and|to|through|&)\s+|(?<=i)[-\u2013](?=i)|(?<=\d),\s*(?=\d)"
    r"|(?:\s*,\s*|\s+[-\u2013]\s+)(?!associate|graduate|\d))"
)
_LEVELS_OFFERED = re.compile(
    rf"(?<!\w)(?:{_LEVEL}(?:{_JOINED}{_LEVEL})+"
    # "Intern / Full-Time" is two jobs; "Intern - Full-Time" is one full-time internship.
    r"|intern(?:ship)?s?(?:\s*/\s*|\s+or\s+)full[ -]?time"
    r"|full[ -]?time(?:\s*/\s*|\s+or\s+)intern(?:ship)?s?)(?!\w)",
    re.I,
)
#: "Software Engineer I/Software Engineer II": the same job named again for each level.
_JOB_AGAIN = re.compile(
    rf"(?<!\w)(\w+(?: \w+){{0,3}}) ({_LEVEL})(\s*[/,&]\s*|\s+(?:or|and)\s+)\1 (?={_LEVEL}(?!\w))",
    re.I,
)


def _is_an_offer(found: re.Match[str]) -> bool:
    """Say whether levels in a row are choices, not one job described ("Intern - Junior/Senior").

    With commas or dashes, a list of level words stands on its own: in brackets, after a comma, or
    at the end. "Program Lead, Intern & Entry Level" and "Associate - Senior Manager" are one job.
    """
    levels = found[0].lower()
    if "intern" in levels and re.search(r"\bjunior\b", levels):
        return False  # years of college
    if re.search(r"\bgraduate\b", levels) and "/" not in levels:
        others = re.sub(r"\bgraduate\b", " ", levels)
        if not re.search(rf"(?<!\w){_EARLY}(?!\w)", others):
            return False  # "Senior & Graduate Recruiter"
    if not re.search(r",|\s[-\u2013]\s", levels):
        return True
    if re.fullmatch(r"(?:[iv]+|\d|or|and|to|through|\W)+", levels):
        return True
    before, after = found.string[: found.start()].rstrip(), found.string[found.end() :].lstrip()
    return not re.search(r"[\w)]$", before) and not re.match(r"[A-Za-z]", after)


_ABOVE = r"(?:senior|sr\.?|lead|staff|principal)"


def _without_offers(title: str, excluded: list[list[str]]) -> str:
    """Return `title` without each list of levels that offers an early one the user didn't exclude.

    "Software Engineer, Intern/New Grad" is a new-grad job too, so "intern" there is no certain hit.
    """

    def keep(offer: re.Match[str]) -> str:
        if not _is_an_offer(offer):
            return offer[0]
        early = [_words(found) for found in re.findall(rf"(?<!\w){_EARLY}(?!\w)", offer[0], re.I)]
        if re.search(r"full[ -]?time", offer[0], re.I):
            early.append(["full", "time"])
        wanted = [e for e in early if not any(_contains(e, [{w} for w in x]) for x in excluded)]
        return " | " if wanted else offer[0]

    # "(Senior) Backend Engineer" and "Scientist / Senior Scientist" are the plain job too (CH-371).
    title = re.sub(rf"\({_ABOVE}\)\s*(?=\w)", " | ", title, flags=re.I)
    again = rf"(?<!\w)((?:\w+ ){{0,3}}\w+)(?:\s*/\s*|\s+or\s+){_ABOVE}\s+\1(?!\w)"
    title = re.sub(again, r"\1", title, flags=re.I)
    return _LEVELS_OFFERED.sub(keep, _JOB_AGAIN.sub(r"\1 \2\3", title))


def _loose_forms(word: str) -> set[str]:
    """Return the other words that count as `word` (plurals, endings, abbreviations)."""
    forms = {word + suffix for suffix in _SUFFIXES}
    for short, long in ABBREVIATIONS.items():
        if word == long.split()[0] and " " not in long:
            forms.add(short)
        if word == short:
            forms.update(long.split() if " " not in long else {long.split()[0]})
    return forms


def _without_technical_staff(words: list[str]) -> list[str]:
    """Return `words` without the "staff" of each "technical staff"."""
    return [w for i, w in enumerate(words) if words[max(i - 1, 0) : i + 1] != _TECHNICAL_STAFF]


def _title_matches(excluded: list[str], title: str) -> tuple[list[str], list[str]]:
    """Return (exact hits, loose-hit explanations) of excluded entries in `title`.

    An exact hit is the same whole word, or for an entry of several words ("vice president") the
    same words in a row: one of its words alone is not a hit (CH-224). A loose hit has a plural or
    ending of a word, an abbreviation ("Sr." for "senior"), or a phrase split by punctuation; it is
    reported with the words involved so it can be shown. An entry in another script matches nothing.
    """
    title = title[:_TITLE_LIMIT]
    all_words = _words(title)
    parts = [_words(part) for part in _PHRASE_BREAK.split(title)]
    entries = [words for e in _ENTRY_BREAK.split("\n".join(excluded)) if (words := _words(e))]
    rest = _words(_without_offers(title, entries))
    exact: set[str] = set()
    loose: dict[str, str] = {}
    for entry in _ENTRY_BREAK.split("\n".join(excluded)):
        wanted = _words(entry)
        if not wanted or _has_other_script(entry):
            continue
        name = " ".join(wanted)
        same = [{word} for word in wanted]
        # An entry with its own punctuation ("engineer (contract)") is looked for across it.
        where = [all_words] if _PHRASE_BREAK.search(entry) else parts
        if name == "staff" and _contains(all_words, [{word} for word in _TECHNICAL_STAFF]):
            where = [_without_technical_staff(part) for part in where]
            loose[name] = "'Technical Staff' in the title is a job name, not the level 'staff'"
        if any(_contains(part, same) for part in where):
            if _contains(rest, same):
                loose.pop(name, None)
                exact.add(name)
            else:
                loose[name] = f"the title offers '{name}', which you excluded, beside another level"
        elif name in loose:
            continue
        elif found := _contains(all_words, [_loose_forms(word) | {word} for word in wanted]):
            loose[name] = (
                f"the title has the words of '{name}', which you excluded, but split by punctuation"
                if found == wanted
                else f"'{' '.join(found)}' in the title looks like your excluded word '{name}'"
            )
        elif "/" in entry and (sides := _title_matches(entry.split("/"), title)[0]):
            # "senior/staff" may mean either word; "CI/CD" doesn't. Flag it, don't guess.
            loose[name] = (
                f"the title has '{sides[0]}', part of your excluded entry '{entry.strip()}'"
            )
    return sorted(exact), [loose[name] for name in sorted(loose)]


def _metro_names(city: str) -> set[str]:
    """Return the built-in other names of the area `city` is in."""
    names: set[str] = set()
    for group in BUILT_IN_PLACES:
        if city in group:
            names.update(group)
    return names - {city}


def _city(place: str) -> str:
    """Return the city part of "Boston, MA" or "Boston MA", spelled for comparing (`place_key`)."""
    head = place.split(",")[0]
    read = parse_place(head)
    return place_key(read.city if read.city and read.region else head)


def _names_city(city: str, place: str) -> bool:
    """Say whether `place` names `city`. A very short name must be a whole word.

    "la" (from "L.A.") is inside "Dallas" and "Atlanta", which are not Los Angeles. This is only
    for Latin letters: Japanese or Chinese names are often two characters, with no word spaces.
    """
    if len(city) <= 3 and city.isascii():
        return re.search(rf"(?<!\w){re.escape(city)}(?!\w)", place) is not None
    return city in place


def _says(names: Iterable[str], text: str) -> bool:
    """Say whether `text` has any of `names` as whole words ("Cambridge MA" is "Cambridge, MA")."""
    plain = text.replace(",", "")
    wanted = (place_key(name).replace(",", "") for name in names)
    return any(name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", plain) for name in wanted)


def _country_code(text: str) -> str | None:
    return next((code for code, names in COUNTRIES.items() if text in names), None)


def _is_new_york(wanted: Place) -> bool:
    """Say whether the wanted place is New York City, by any of its names."""
    return place_key(wanted.city or "") in BUILT_IN_PLACES[0] and wanted.country in ("US", None)


def _in_a_list(city: str, mine: Place, place: Place) -> bool:
    """Say whether the wanted city is one of several with commas: "Boston, New York, NY"."""
    names, home = {city, *_metro_names(city)}, mine.country or city_country(mine.city)
    parts = [part.strip() for part in place_key(place.text).split(",")]
    for i, part in enumerate(parts[:60]):
        others = [p for p in parts[:i] if city_country(p) and p not in names]
        if part not in names or part == "washington":
            continue
        if i and state_code(part.upper()) is not None and not others:
            continue  # the state of "Rochester, New York", but not of "Boston, New York"
        after = parts[i + 1] if i + 1 < len(parts) else ""
        here = city_country(part) == home
        known = city_country(after) is not None and after not in names
        if known and (state_code(after) is None or here) and (here or home == place.country):
            return True  # another city follows
        region = state_code(after.upper()) or _country_code(after) or after.endswith(" county")
        if here and home == place.country and after and not region:
            return True  # a city that isn't on our list: "Boston, Charlotte, NC"
        if parts[i + 1 : i + 3] == ["washington", "dc"]:
            return True
        if i and home is not None and (not after or after in COUNTRIES.get(home, ())):
            return True
    return False


def _names_mine_later(city: str, mine: Place, place: Place) -> bool:
    """Say whether the wanted city comes after something else: "HQ - New York, NY" (CH-302).

    The first part may be a street, a neighborhood, or another city. A city counts there only with
    its own state beside it, or, outside those, as a part of its own in the right country: the
    "New York" of "Rochester, New York" is the state.
    """
    text = place_key(place.text)
    new_york = "NY" if _is_new_york(mine) and mine.country else None  # "New York, USA"
    if home := state_code(mine.region) or new_york:
        names = {city, *_metro_names(city)}
        spelled = (home, US_STATES.get(home) or CA_PROVINCES.get(home, ""))
        with_state = [f"{name} {state}" for name in names for state in spelled]
        with_state += [n for n in names if state_code(n.rpartition(" ")[2].upper()) == home]
        return _says(with_state, text)
    parts = [part.strip() for part in text.split(",")]
    country = mine.country or city_country(mine.city)
    return city in parts[1:] and state_code(mine.city) is None and country == place.country


def is_in(place: Place, wanted: str, own_names: Iterable[str]) -> bool:
    """Say whether `place` is the `wanted` city, or goes by one of its other names.

    When a place says its city and state or country, only the city part is compared, and the rest
    must agree (CH-295): "Rochester, New York" is not New York City, nor is "Cambridge, UK" the one
    in Massachusetts. Any other text is searched as a whole. The user's own names always count.
    """
    text, city, mine = place_key(place.text), _city(wanted), parse_place(wanted)
    if _says(own_names, text):
        return True
    if place.city is None or place.country is None or place_key(place.city) == "us":
        return bool(city) and (_names_city(city, text) or _says(_metro_names(city), text))
    state = state_code(place.region)
    if mine.city is None and mine.region is not None:  # a whole state: "New York", "California"
        if state is not None and state == mine.region and place.country == mine.country:
            return True
    elif _names_mine_later(city, mine, place) or _in_a_list(city, mine, place):
        return True
    elif text == f"{city}, {(mine.country or '').lower()}":  # "Stuttgart, DE" isn't in Delaware
        return True
    elif (home := mine.country or city_country(mine.city)) and home != place.country:
        return False
    elif (there := state_code(mine.region)) and state and there != state:
        return False
    here = place_key(place.city)
    named = f"{here} {place_key(state or place.region or '')}".strip()
    return bool(city) and (_names_city(city, here) or _says(_metro_names(city), named))


def _mode_switched_off(constraints: HardConstraints, mode: str) -> str | None:
    """Return the reason if the job's work mode is one the user turned off, else None."""
    allowed = {
        "remote": constraints.remote_ok,
        "hybrid": constraints.hybrid_ok,
        "onsite": constraints.onsite_ok,
    }
    if mode in allowed and not allowed[mode]:
        return f"{mode}, and you turned {mode} off"
    return None


def _country_wanted(wanted: str) -> str | None:
    """Return the country if a wanted place is a whole one ("Germany"), not a city or a region."""
    place = parse_place(wanted)
    return place.country if place.city is None and place.region is None else None


def _mentions(place: Place, wanted: Place) -> bool:
    """Say whether a place's text names the wanted city in a way `is_in` doesn't read (CH-312).

    "United States - New York", "HQ - New York" and "New York/Boston, MA" may well be the city, so a
    model reads the posting first. After another place and a comma, "New York" and "Washington" are
    states ("Rochester, New York"), and a state or country after the city must be its own.
    """
    city, home = place_key(wanted.city or ""), wanted.country or city_country(wanted.city)
    names = {name for name in {city, *_metro_names(city)} if name}
    pieces = re.split(r"(\s+[-\u2013\u2014]\s+|[,/&+()]|\s+and\s+)", place.text)
    parts = [place_key(piece) for piece in pieces[::2]]
    while len(parts) > 1 and (_NO_CITY.fullmatch(parts[0]) or parts[0] == "office"):
        parts, pieces = parts[1:], pieces[2:]
    for i, part in enumerate(parts):
        if part not in names:
            continue
        before = parts[i - 1] if i else ""
        a_region = _country_code(before) or state_code(before.upper()) or before == "us"
        if i and state_code(part.upper()) and not a_region:
            if before in _UPSTATE or pieces[2 * i - 1].strip() == ",":
                continue
        # What follows with commas says where that city is: "London, Ontario, Canada".
        elsewhere = False
        for j in range(i + 1, len(parts)):
            if pieces[2 * j - 1].strip() != ",":
                break
            state = state_code(parts[j].upper()) if not city_country(parts[j]) else None
            country = _country_code(parts[j]) or (state and ("US" if state in US_STATES else "CA"))
            elsewhere |= bool(country and home and country != home)
            elsewhere |= bool(state and state_code(wanted.region) not in (None, state))
        if elsewhere:
            continue
        return True
    return False


def _state_first(text: str) -> str:
    """Return "cambridge ma" for "USA - MA - Cambridge", as some boards order it, else ""."""
    parts = [part.strip() for part in re.split(r"\s+[-\u2013\u2014]\s+|,", text) if part.strip()]
    if len(parts) != 3 or parse_place(parts[0]).country != "US" or not state_code(parts[1]):
        return ""
    return place_key(f"{parts[2]} {state_code(parts[1])}")


def _could_include(place: Place, wanted: Place) -> bool:
    """Say whether a place that names no city ("United States") could mean the `wanted` one."""
    home = wanted.country or city_country(wanted.city)
    if wanted.city and _mentions(place, wanted):
        return True
    bare = state_code(place.city) if len(place.city or "") == 2 else None
    if bare in US_STATES and place.region is None and place.country is None:  # "NY" alone
        place = Place(place.text, region=bare, country="US")
    if _VAGUE.search(place.text):  # "Multiple locations", but not "Multiple locations, India"
        return home is None or may_be_in(place, home)
    if place.city and place.region is None and _NO_CITY.fullmatch(place_key(place.city)):
        return home is None or may_be_in(place, home)  # "Headquarters, United States"
    if place.city and state_code(place.region) == "NY" and _is_new_york(wanted):
        parts = [part.strip() for part in place_key(place.text).split(",")]
        return "new york" in parts[1:] and parts[0] not in _UPSTATE
    if place_key(place.city or "") in _BESIDE_BOSTON and not place.region:
        mine = place_key(wanted.city or "")
        if "boston" in (mine, *_metro_names(mine)):  # "Cambridge, USA" may be the one beside it
            return place.country in (None, "US")
    if _state_first(place.text) in _metro_names(place_key(wanted.city or "")):
        return True
    told = state_code(place.region) or state_code(place.city)
    if wanted.city is None and wanted.region and place.city and not told and not place.country:
        # "Boston" alone, for who wants Massachusetts. "Springfield" doesn't say which state.
        state = state_of_city(place.text)
        return state == state_code(wanted.region) if state else may_be_in(place, home or "US")
    if wanted.city is None and wanted.region and place.city and place.country == home and not told:
        return True  # "Toronto, Canada" doesn't say its province
    if place.city is not None and place_key(place.city) == "us":  # "U.S."
        place = parse_place("United States")
    elif place.city is not None and place.region is None and place.country == "US":  # "MA, US"
        code = state_code(place.city)
        place = Place(place.text, region=code, country="US") if code else parse_place(place.city)
    if place.city is not None:
        return False
    if home is None:
        return True  # which country the wanted city is in isn't known either
    if place.country is None:
        if place.region is None:  # "Hybrid", but not "Austin, TX (Remote)" for an onsite job
            return names_no_place(place.text)
        states = {code for p in (wanted, place) if (code := state_code(p.region)) is not None}
        return may_be_in(place, home) and len(states) < 2
    here, there = state_code(place.region), state_code(wanted.region)
    return place.country == home and (here is None or there is None or here == there)


#: Every built-in name of a place: "sf", "greater boston".
KNOWN_NAMES = frozenset(name for group in BUILT_IN_PLACES for name in group)
#: "Seattle area", "Greater Chicago", "Denver metro area".
_AROUND_A_CITY = re.compile(
    r"(?:the\s+)?(?:greater\s+)?(\S.*?)(?:\s+(?:metro(?:politan)?(?:\s+area)?|area))?", re.I
)


def _as_a_place(wanted: str) -> str:
    """Return the city of "Seattle area" or "Greater Chicago, IL", and any other place as it is.

    Read as the name of a city, "Seattle area" matched no job, and every job there was hidden
    (CH-349).
    """
    city, comma, rest = wanted.strip().partition(",")
    if place_key(city) in KNOWN_NAMES:  # "Bay Area" is a name itself
        return wanted
    around = _AROUND_A_CITY.fullmatch(city)
    if around is None or around[1] == city or around[1].lower().endswith("bay"):
        return wanted
    return f"{around[1]}{comma}{rest}"


def _read_wanted(wanted: str) -> Place:
    """Read a wanted place. A state's code alone ("MA") is the whole state (CH-349).

    "LA" and "DC" are the cities, as people write them.
    """
    code = wanted.strip()
    if code in US_STATES and place_key(code) not in KNOWN_NAMES:
        return Place(wanted, region=code, country="US")
    return parse_place(wanted)


def _in_state(place: Place, code: str | None) -> bool:
    """Say whether a place is in the US state with this code, and not "Tbilisi, Georgia"."""
    abroad = city_country(place.city) not in (None, "US")
    return place.country == "US" and state_code(place.region) == code and not abroad


def _with_plain_places(constraints: HardConstraints) -> HardConstraints:
    """Return the constraints with each wanted place spelled as in `_as_a_place`."""
    plain = {wanted: _as_a_place(wanted) for wanted in constraints.locations}
    if all(wanted == place for wanted, place in plain.items()):
        return constraints
    names = dict(constraints.location_aliases)
    for wanted, place in plain.items():
        if wanted in names:
            names[place] = (
                [*names.get(place, []), *names[wanted]] if place != wanted else names[place]
            )
    return constraints.model_copy(
        update={"locations": list(plain.values()), "location_aliases": names}
    )


def listed_places(session: Session, job: Job) -> str | None:
    """Return where `job` is, by its own listing and those of its open copies at other sources.

    The Muse may name one office of a job for which the company's board names three. Only one of
    the two is shown, and it stands for both (CH-349).
    """
    root = job.duplicate_of_id or job.id
    copies = session.scalars(
        select(Job.location)
        .where(
            or_(Job.duplicate_of_id == root, Job.id == root),
            Job.id != job.id,
            Job.status != "closed",
            Job.source_id.not_in(stopped_sources()),
            Job.location.is_not(None),
        )
        .order_by(Job.id)
    ).all()
    if not copies:
        return job.location
    return join_places(
        part for text in (job.location or "", *copies) for part in (text or "").split(";")
    )


def _office_there(job: Job, constraints: HardConstraints) -> str | None:
    """Say that Greenhouse lists an office of yours for a job whose place is given as another.

    Companies fill in those offices loosely, so this never passes a job for sure. It is read from
    the saved record, so no posting is read, and paid for, again (CH-368).
    """
    offices = (job.raw_payload or {}).get("offices")
    for office in offices if isinstance(offices, list) else []:
        if isinstance(office, dict):
            place = office.get("location") or office.get("name")
            if isinstance(place, str) and _location_ok(constraints, [place], None)[0]:
                return f"its listing also names an office in {place}"
    return None


def _location_ok(
    constraints: HardConstraints,
    job_places: list[str],
    fields: JobFields | None,
    listed: str | None = None,
    title: str = "",
) -> tuple[bool | None, str]:
    """Return (True/False/None for unknown, why) for the location rules.

    `job_places` are the places read from the posting's text, or else the listed one. `listed` is
    what the job board says: an office only it names counts too (CH-290).
    """
    if not constraints.locations:
        return True, ""
    if constraints.remote_ok and fields is not None and fields.remote == "remote":
        return True, ""  # a remote job passes from anywhere
    if not job_places:
        return None, "no location was found for this job"
    read_places = parse_places([*job_places, *([listed] if listed else [])])
    for wanted in constraints.locations:
        if country_matches(
            wanted, read_places
        ):  # "Germany" matches "Berlin, Germany", "Munich, DE"
            return True, ""
        own_names = constraints.location_aliases.get(wanted, [])
        mine = _read_wanted(wanted)
        if mine != parse_place(wanted):  # a state's code
            found = any(
                _in_state(place, mine.region) or _says(own_names, place_key(place.text))
                for place in read_places
            )
        else:
            found = any(is_in(place, wanted, own_names) for place in read_places)
        if mine.city is None and mine.region and not found:  # "Boston" alone (CH-371)
            bare = [p for p in read_places if p.city and not p.country and not state_code(p.region)]
            state = state_code(mine.region)
            found = state is not None and any(state_of_city(p.text) == state for p in bare)
        if found:
            return True, ""
    where = ", ".join(job_places)
    mode = fields.remote if fields else "unknown"
    if constraints.remote_ok and mode == "unknown":
        if _REMOTE_LISTED.search(listed or ""):
            return None, f"it is listed as {listed}, but the posting doesn't say if it is remote"
        if _REMOTE_TITLE.search(title):
            return None, "its title says it is remote, but the posting doesn't say so"
    read_places = parse_places(job_places)
    countries = [c for wanted in constraints.locations if (c := _country_wanted(wanted))]
    if any(may_be_in(place, country) for place in read_places for country in countries):
        # "San Francisco" may well be in the wanted "United States": not knowing never rejects a job
        return None, f"the country of {where} couldn't be read"
    for wanted in constraints.locations:
        mine = _read_wanted(wanted)
        if mine.city and any(_mentions(place, mine) for place in read_places):
            return None, f"{where} seems to include {mine.city}"  # not sure enough to pass it
    if any(
        _could_include(place, _read_wanted(wanted))
        for place in read_places
        for wanted in constraints.locations
        if constraints.remote_ok or not place.remote
    ):
        told = all(_read_wanted(wanted).city is None for wanted in constraints.locations)
        named = all(place.city for place in read_places)
        return None, f"{where} doesn't say which {'state' if told and named else 'city'}"
    return False, f"located in {where}, outside your locations"


#: A dollar range: "$72,000 - $85,000", "$72K to 85K", "between $72,000 and $85,000", "$72-85K".
_PER_YEAR = r"(?:\.00)?(?:\s?(?:/|per\s|a\s)\s?(?:yr|year|annum)\b\.?)?(?:\s?USD\b)?"
_RANGE = re.compile(
    rf"\$\s?(\d{{2,3}})(?:,(\d{{3}})(?![,\d])|[kK])?{_PER_YEAR}"
    r"\s{0,3}(?:-|\u2013|\u2014|\bto\b|\band\b)\s{0,3}"
    r"\$?\s?(\d{2,3})(?:,(\d{3})(?![,\d])|[kK]\b)"
)
#: What makes a range no pay, or pay for another job in the same posting, and before the range, pay
#: that isn't sure. "$72,000 - $85,000 plus bonus" is still pay.
_NO_PAY = (
    r"grants?|budgets?|insurance|coverage|loans?|portfolios?|customers?|clients?|revenue|deals?"
    r"|accounts?|invest\w*|funds?|funding|donat\w*|gifts?|contracts?|senior|sr|staff|principal|lead"
    r"|manager|director"
)
_NOT_SURE = r"quotas?|ote|on[- ]target|bonus\w*|commissions?"
#: How far from a range a word still says what it is about.
_ABOUT = 150
_NO_PAY_BEFORE = re.compile(rf"\b(?:{_NO_PAY}|{_NOT_SURE})\b", re.I)
_NO_PAY_AFTER = re.compile(rf"\b(?:{_NO_PAY}|ote|on[- ]target)\b", re.I)


def _ranges_of_pay(posting: str) -> list[int]:
    """Return the top of each range in a posting that reads as yearly pay for the job."""
    tops = []
    for sentence in re.split(r"[\n;]|\.\s", posting):
        for found in _RANGE.finditer(sentence):
            a, b, c, d = found.groups()
            low, top = int(f"{a}{b or '000'}"), int(f"{c}{d or '000'}")
            if (
                believable_pay(low, top)
                and top <= 2 * low
                and not _NO_PAY_BEFORE.search(
                    sentence, max(found.start() - _ABOUT, 0), found.start()
                )
                and not _NO_PAY_AFTER.search(sentence, found.end(), found.end() + _ABOUT)
            ):
                tops.append(top)
    return tops


def _pay_ok(minimum: int, fields: JobFields | None, posting: str = "") -> tuple[bool | None, str]:
    """Return (True/False/None for unknown, why) for the minimum salary.

    A posting may list pay by state, and the model returns only one of the ranges. Another range
    that reaches the minimum leaves it open which one is meant (CH-366).
    """
    low = (fields.salary_min_usd or None) if fields else None
    top = fields.salary_max_usd if fields else None
    if (low or top) and pays_other_money(posting):
        return None, "the pay is not in US dollars"
    if not believable_pay(low, top):
        listed = " to ".join(f"${pay:,}" for pay in (low, top) if pay is not None)
        return None, f"the listed pay ({listed}) doesn't read as a yearly range"
    if not top:
        if low is None:
            return None, "no salary was listed"
        return (True, "") if low >= minimum else (None, f"pay starts at ${low:,}; no top is listed")
    starts = rf"\b(?:start(?:s|ing)?|from|minimum)\b[^.\n$]{{0,30}}\$\s?{top:,}"
    if top == low and top < minimum and re.search(starts, posting, re.I):
        return None, f"pay starts at ${top:,}; no top is listed"
    if top < minimum and any(pay >= minimum for pay in _ranges_of_pay(posting)):
        return None, f"pay was read as up to ${top:,}, but the posting also lists a higher range"
    if top < minimum:
        return False, f"pay tops out at ${top:,}, below your ${minimum:,}"
    return True, ""


_BACHELOR = (
    r"(?<!\w)(?:(?i:bachelor)(?:['\u2019]?s)?|(?i:undergraduate)|B\.?S\.?(?:[Cc]\.?)?|B\.?A\.?"
    r"|B\.?S\.?[ECM]\.?(?:E\.?)?|BLA|B\.?Arch\.?|B\.?Eng\.?|B\.?Tech\.?)(?!\w)"
)
_MASTER_WORDS = (
    r"(?i:master)(?:['\u2019]?s)?|M\.?S\.?(?:[Cc]\.?)?|M\.?A\.?|M\.?S\.?[ECM]\.?(?:E\.?)?|MLA|M\.?Arch\.?"
    r"|MBA|M\.?Eng\.?|M\.?Tech\.?"
)
_DOCTOR_WORDS = r"(?i:doctorate|ph\.?\s?d)(?:['\u2019]?s)?"
_MASTER = rf"(?<!\w)(?:{_MASTER_WORDS})(?!\w)"
_DOCTOR = rf"(?<!\w)(?:{_DOCTOR_WORDS})(?!\w)"
_HIGHER = (
    rf"(?<!\w)(?:{_MASTER_WORDS}|{_DOCTOR_WORDS}"
    r"|(?i:(?:advanced|graduate)\s+degree|higher|above))(?!\w)"
)
_OR = r"[^.;\n]{0,60}?(?:(?<!\w)(?i:or)\s|/)\s{0,3}(?:(?i:an?)\s)?\s{0,3}"


_BACHELOR_WILL_DO = re.compile(
    rf"{_BACHELOR}{_OR}{_HIGHER}|{_HIGHER}{_OR}{_BACHELOR}|{_BACHELOR}\s*,\s*{_HIGHER}[^.;\n]{{0,20}}\bor\b"
)
_MASTER_WILL_DO = re.compile(
    rf"{_MASTER}{_OR}{_DOCTOR}|{_DOCTOR}{_OR}{_MASTER}|{_DOCTOR}[^.\n]{{0,60}};\s*or\s+(?:an?\s+)?{_MASTER}"
)
#: How a posting names each degree that a model can read as required.
_NAMED = {
    "bachelor": _BACHELOR,
    "master": rf"(?:{_MASTER}|(?<!\w)(?i:(?:advanced|graduate)\s+degree)(?!\w))",
    "phd": _DOCTOR,
}
_GENERAL = r"(?:(?:practical|work|working|professional|industry|relevant|related|job)\s+){0,3}"
#: "Master's degree or equivalent practical experience", by the degree read as required. The model
#: has a field for it, but may miss it (CH-346). "PyTorch or equivalent deep learning experience" is
#: about a tool, and "equivalent experience is not accepted" offers nothing.
_EXPERIENCE_WILL_DO = {
    needed: re.compile(
        rf"{named}[^.;\n]{{0,60}}?(?i:\bor\s+(?:an?\s+|the\s+)?(?:equivalent|comparable)\s+"
        rf"(?:{_GENERAL}|combination\s+of\s+[^.;\n]{{0,40}}?)experience)\b"
        r"(?!\s+(?i:(?:is|are|will|does|may)\s+)?(?i:not|cannot)\b)"
    )
    for needed, named in _NAMED.items()
}


def _lower_will_do(degree: str, needed: str) -> re.Pattern[str]:
    """Return a pattern for more ways to say that `degree` is enough, though `needed` is named.

    "BS, MS, PhD", "Bachelor's and Master's students", "BS (MS preferred)" (CH-346). Only for text
    without what `_NOT_ABOUT_YOU` finds.
    """
    higher = _NAMED[needed]
    between = rf"(?:(?!{_HIGHER})[^.\n]){{0,60}}"
    return re.compile(
        rf"{degree}\s*,\s*{_HIGHER}\s*(?:,|/|&|\band\b|\bor\b)"
        rf"|{degree}{between};\s*or\s+(?:an?\s+)?{higher}"
        rf"|{degree}(?:,|\s+and|\s*&)\s+{_HIGHER}\s+(?i:students|candidates|graduates|grads)\b"
        rf"|{degree}{between}{higher}(?i:\s+degree)?\s+(?i:is\s+)?(?i:preferred|a plus|desired)\b"
    )


_LOWER_WILL_DO = {
    (level, needed): _lower_will_do(degree, needed)
    for level, degree, needed in (
        ("bachelor", _BACHELOR, "master"),
        ("bachelor", _BACHELOR, "phd"),
        ("master", _MASTER, "phd"),
    )
}
#: "MS" that is mass spectrometry, and the students someone in the job would teach.
_NOT_ABOUT_YOU = re.compile(
    r"\b(?:LC|GC|HPLC|UPLC|ICP|MALDI|TOF)[-/ ]?MS(?:/MS)?\b|\bMS/MS\b"
    r"|\b(?i:mentor|supervis|advis|teach|taught|tutor|coach)\w*[^\n]*?(?=\.\s|\n|$)"
)


#: What follows a degree that is only wished for: "Master's degree in CS strongly preferred".
#: Only for a posting that names a lower degree too, so what stands between may be anything.
_WISHED_BESIDE = re.compile(
    r"(?:\s+degree)?(?:\s+in\s+[^.;,\n]{0,40}?)?\s+(?:is\s+)?(?:strongly\s+|highly\s+)?"
    r"(?:preferred|a plus|desired)\b",
    re.I,
)
_OR_HIGHER = rf"(?:\s*(?:/|\bor\b|\band/or\b)\s*(?:an?\s+)?{_HIGHER}(?:\s+degree)?)*"
_WISHED = re.compile(
    # "MS or PhD preferred", "advanced degree (MS or PhD) preferred". But not past another degree or
    # wish: "Master's in statistics (PhD preferred)" (CH-366).
    rf"(?:\s+degree)?{_OR_HIGHER}(?:\s*\(\s*{_HIGHER}{_OR_HIGHER}\s*\))?\)?"
    r"(?:\s+in\s+(?:(?!\bwith\b|\bph\.?\s?d|\bdoctor|\bmba\b)[^.;,(\n]){0,40}?)?"
    r"(?:\s*\((?:or\s+)?(?:a\s+)?(?:related|similar|relevant)[^)\n]{0,30}\))?"
    r"\s+(?:(?:is|are|would\s+be)\s+)?(?:strongly\s+|highly\s+)?(?:preferred|a plus|desired)\b",
    re.I,
)


#: A benefit: "tuition assistance toward a bachelor's, master's or doctoral degree".
_TUITION = re.compile(
    r"\b(?:tuition|education(?:al)?\s+(?:stipend|assistance|benefits?|reimbursement))\b"
    r"[^\n]*?(?=\.\s|\n|$)",
    re.I,
)
#: "Preferred Education: Master's degree", "Education preferred: Masters".
_WISHED_EDUCATION = re.compile(r"\b(?:preferred\s+education|education\s+preferred)\s*:[^\n]*", re.I)


#: A heading over what is only wished for: "Preferred qualifications:", "Nice to have".
_WISHES = re.compile(
    r"^(?P<before>[^\n:]{0,20}\b)?(?:preferred|desired|nice[- ]to[- ]haves?"
    r"|bonus\s+(?:points|skills|qualifications))\b[^\n:]{0,60}(?P<colon>:)?(?P<rest>.*)$",
    re.I,
)
_WISHES_END = re.compile(
    r"^(?:preferred|desired|nice[- ]to[- ]haves?|.*\b(?:qualifications|skills|experience|education"
    r"|requirements|points))$",
    re.I,
)
_NEEDS = re.compile(r"\b(?:required?|requires|requirements|must|minimum|basic)\b", re.I)
#: Words of a heading that only look like a need: "Nice to have (not required)".
_NO_NEED = re.compile(
    r"\(?\bnot required\b\)?|(?<=preferred )requirements|(?<=desired )requirements", re.I
)
#: A line that starts another part: "Education: ...", "Education and Experience", "About Acme".
_NEW_PART = re.compile(
    r"^(?:[^\n:]{1,40}:.*|(?:education|academic|eligibility)\b(?:\W+\w+){0,4}"
    r"|(?:your\s+)?(?:qualifications|skills|experience(?:\s+(?:and|&)\s+\w+)?)"
    r"|what\s+you\b.*|who\s+you\b.*|you\s+(?:have|are|will)\b.*|about\b.*|responsibilities"
    r"|benefits|compensation|salary|the\s+role|our\s+\w+|how\s+to\s+apply|why\s+\w+.*|location"
    r"|perks.*)$",
    re.I,
)
_ANY_DEGREE = re.compile(rf"{_BACHELOR}|{_HIGHER}")


def _without_wishes(posting: str) -> str:
    """Return a posting without the parts about what is only preferred (CH-366).

    A part goes on to the next heading. Its text has no blank lines, so the headings are all there
    is. In doubt a line stays, and what it asks for counts.
    """
    kept, wished = [], False
    for line in map(str.strip, posting.split("\n")):
        found = _WISHES.match(line)
        heading = _NO_NEED.sub("", line.partition(":")[0]).strip()
        if found and _ANY_DEGREE.search(found["before"] or ""):
            found = None  # "MS in CS (PhD preferred) with experience" is a requirement
        rest = (found["rest"] or "").strip() if found else ""
        if found and not _NEEDS.search(heading) and (found["colon"] or _WISHES_END.match(line)):
            wished = not rest  # "Preferred: Python" is one line; "Preferred:" a whole part
            continue
        if wished and (_NEEDS.search(line) or _NEW_PART.match(line)):
            wished = False
        if not wished:
            kept.append(line)
    return "\n".join(kept)


def _no_higher_needed(posting: str, needed: str, highest: str) -> bool:
    """Say whether every degree above yours that a posting names is only preferred (CH-366).

    "PhD required, MS preferred" read as a master's still asks for more than a bachelor's.
    """
    posting = _TUITION.sub(" ", re.sub(r"(?<=[a-z]),\s*MA\b", " ", posting))
    if not re.search(_NAMED[needed], posting):
        return False
    rest = _without_wishes(posting)
    above = [_NAMED[degree] for degree in _NAMED if rank(degree) > rank(highest)]
    return all(_WISHED.match(rest, found.end()) for d in above for found in re.finditer(d, rest))


#: "BS with 1+ years", and on the next line "MS with 0+ years": either will do.
_YEARS = r"[^.;\n]{0,60}?\d\+?[^.;\n]{0,10}years?"
_DEGREE_BY_YEARS = re.compile(
    rf"{_BACHELOR}{_YEARS}[^.;\n]{{0,40}}(?:[;,]|\n)[\s*\u2022-]{{0,5}}(?:(?i:or|and)\s+)?{_HIGHER}{_YEARS}"
)


#: "PhD in <several fields> with 0+ years, or MS with 3+ years".
_MASTER_BY_YEARS = re.compile(
    rf"{_DOCTOR}\.?[^.;\n]{{0,160}}[;,\n]\s{{0,3}}(?:(?i:or)\s+)?(?:(?i:an?)\s+)?{_MASTER}\.?{_YEARS}"
)


def _only_wished_for(posting: str, needed: str) -> bool:
    """Say whether a posting names the `needed` degree, and each time only as "preferred"."""
    posting = re.sub(r"(?<=[a-z]),\s*MA\b", " ", posting)  # Massachusetts, not a degree
    named = [found.end() for found in re.finditer(_NAMED[needed], posting)]
    wished = [found.span() for found in _WISHED_EDUCATION.finditer(posting)]
    return bool(named) and all(
        _WISHED.match(posting, end)
        or _WISHED_BESIDE.match(posting, end)
        or any(a < end <= b for a, b in wished)
        for end in named
    )


def _names_your_degree(posting: str, needed: str, highest: str) -> str | None:
    """Return the degree you have that a posting names as enough, though it was read otherwise."""
    posting = _TUITION.sub(" ", posting)
    about_you = _NOT_ABOUT_YOU.sub(" ", posting)
    if rank(highest) >= rank("bachelor") and (
        _BACHELOR_WILL_DO.search(posting)
        or _LOWER_WILL_DO["bachelor", needed].search(about_you)
        or (_only_wished_for(posting, needed) and re.search(_BACHELOR, about_you))
        or _DEGREE_BY_YEARS.search(about_you)
    ):
        return "bachelor's"
    if rank(highest) >= rank("master") and (
        _MASTER_WILL_DO.search(about_you)
        or _LOWER_WILL_DO["master", needed].search(about_you)
        or _MASTER_BY_YEARS.search(about_you)
    ):
        return "master's"
    return None


#: "US persons" are citizens and permanent residents, and the model has no choice for them.
#: "No green card or visa sponsorship" is about the employer, not about who may apply (CH-312).
_US_PERSON = re.compile(
    r"\b(?:(?:permanent residents?|(?:U\.?S\.?|United States) persons?|LPRs?)\b"
    # The status alone counts only where it is offered beside citizenship (CH-346).
    r"|citizen(?:s|ship)?\b[^.;\n]{0,40}(?:\bor\s|/)\s*(?:\w+\s+){0,3}permanent residen(?:cy|ce)\b"
    r"(?!\s+(?:sponsor|support|process|filing|application))"
    r"|permanent residen(?:cy|ce)\s+or\s+(?:U\.?S\.?\s+)?citizen"
    r"|green[ -]?card(?!s?(?:\s*(?:/|,|\bor\b|\band\b)\s*(?:(?:work|employment|other)\s+)?"
    r"(?:visas?|H-?1B)(?:\s+or\s+\w+)?)?\s+(?:sponsor|support|process|filing|application))(?:s|\b))",
    re.I,
)
#: "No green cards" and "we do not sponsor work visas or green cards" offer nothing either.
_NOT_AN_OFFER = re.compile(
    r"\bno\s+green[ -]?cards\b|\bsponsor(?:ship)?\s+(?:of\s+|for\s+)?"
    r"(?:(?:\w+\s+)?visas?\s*(?:,|/|\bor\b|\band\b|\bnor\b)\s*)?green[ -]?cards?\b",
    re.I,
)
#: "Green card holders are not eligible", "no permanent residents": citizens only after all. The
#: status alone ("green card", "permanent residency") counts only where it is said not to be enough.
_HOLDERS = r"(?:permanent residents|green[ -]?card holders)"
_STATUS = r"(?:permanent residen(?:t|ce|cy)(?: status)?|green[ -]?cards?(?: status)?)"
_CITIZENS_ONLY = re.compile(
    r"\bincluding\s+(?:lawful\s+)?permanent\s+residents,?\s+(?:will|are|may)\s+not\b|"
    rf"\b(?:no|not|excluding|except)\s+(?:U\.?S\.?\s+)?{_HOLDERS}\b"
    rf"|\b{_HOLDERS}\s+(?:(?:are|will|do|may)\s+not|cannot|can['\u2019]t|are\s+ineligible"
    r"|not\s+(?:accepted|eligible|considered))\b(?!\s+(?:be\s+)?sponsor)"
    rf"|\b{_STATUS}\s+(?:(?:is|are|does|do|will)\s+)?not\s+(?:be\s+)?"
    r"(?:accepted|eligible|sufficient|considered|enough|qualify)\b",
    re.I,
)


#: "Without regard to citizenship status" is a promise, not a requirement.
_EQUAL_CHANCES = re.compile(
    r"\b(?:without regard to|regardless of)\b[^\n]*?(?=\.\s|\n|$)|\bcitizenship status\b", re.I
)
_CITIZENS = re.compile(r"citizen|\bnationals?\b|\bU\.?S\.? persons?\b|clearance", re.I)
_NOT_ONLY_CITIZENS = re.compile(
    r"\bcitizen(?:s|ship)?\s+(?:is\s+|are\s+)?(?:strongly\s+)?preferred\b"
    r"|\bopen to (?:anyone|everyone|all)[^.\n]{0,30}\b(?:authorized|eligible) to work\b",
    re.I,
)


def _asks_for_citizens(posting: str) -> bool:
    """Say whether a posting read as "US citizens only" says anything of the kind (CH-346).

    A model takes "authorized to work in the United States" for it. Without a text there is nothing
    to doubt.
    """
    if not posting:
        return True
    asked = _CITIZENS.search(_EQUAL_CHANCES.sub(" ", posting)) is not None
    return asked and _NOT_ONLY_CITIZENS.search(posting) is None


def _to_the_end_of_term(posting: str, high: date | None) -> date | None:
    """Move an end in March or April to June when the posting asks for "Spring" graduates.

    Degrees of a spring term are given in May or June (CH-349), and of a fall term in December.
    """
    if high and graduates_in_fall(posting, high):
        return date(high.year, 12, 31)
    if high is None or not graduates_in_spring(posting, high):
        return high
    return date(high.year, 6, 30)


def _in_window(graduation: date, earliest: date | None, latest: date | None) -> bool:
    """Say whether `graduation` is in the window, by month: a May date often means "May 2027"."""
    month = (graduation.year, graduation.month)
    after = earliest is None or month >= (earliest.year, earliest.month)
    return after and (latest is None or month <= (latest.year, latest.month))


def _eligibility(
    fields: JobFields | None,
    me: Eligibility,
    reasons: list[str],
    uncertain: list[str],
    posting: str = "",
) -> None:
    """Add the eligibility rules (CH-113): degree level, graduation window, work authorization.

    These are the only eligibility rules. Degree field and job level (new grad, entry, intern) are
    never filters. A fact we lack makes the job `uncertain`, not rejected, and so does an answer
    that the `posting`'s own words put in doubt.
    """
    if fields is None:
        return
    needed = fields.degree_required
    if rank(needed) > rank("none"):
        if me.highest_degree is None:
            uncertain.append(f"requires a {needed} degree; your degree level isn't known")
        elif rank(needed) > rank(me.highest_degree):
            instead = _EXPERIENCE_WILL_DO.get(needed)
            if fields.equivalent_experience_ok == "yes" or (instead and instead.search(posting)):
                uncertain.append(f"requires a {needed} degree (equivalent experience is accepted)")
            elif enough := _names_your_degree(posting, needed, me.highest_degree):
                uncertain.append(f"read as requiring a {needed} degree, but it names a {enough}")
            elif _no_higher_needed(posting, needed, me.highest_degree):
                uncertain.append(f"read as requiring a {needed} degree, but it is only preferred")
            else:
                reasons.append(f"requires a {needed} degree; your highest is {me.highest_degree}")
    low = fields.graduation_earliest
    high = _to_the_end_of_term(posting, fields.graduation_latest)
    if low or high:
        if me.graduation is None:
            uncertain.append("targets a graduation window; your graduation date isn't known")
        elif not believable_window(low, high):
            uncertain.append("targets a graduation window, but its dates don't make sense")
        elif (
            high is not None
            and high.month == 12
            and _in_window(me.graduation, low, high)
            and not _in_window(me.graduation, low, fields.graduation_latest)
        ):  # only the end of the fall term lets it pass
            uncertain.append(f"for fall {me.graduation.year} graduates; check that December counts")
        elif not _in_window(me.graduation, low, high):
            window = f"{low or 'any time'} to {high or 'any time'}"
            broken = high if high and _in_window(me.graduation, low, None) else low
            # "In 2026 or 2027" may come back as January 1 of each: the whole last year counts.
            year_only = high is not None and high == date(me.graduation.year, 1, 1)
            # "Class of 2027" and "New Grad 2027" also want who finishes in December 2026 (CH-349).
            # It may also say by when: "class of 2027 ... by August 2027" (CH-366).
            year = me.graduation.year + 1
            whole = high is not None and (high.year, high.month) == (year, 12)
            just_before = (
                low == date(year, 1, 1)
                and me.graduation.month >= 7
                and (whole or asks_for_class(posting, year))
            )
            if broken == high and year_only and not graduates_by_january(posting, high):
                uncertain.append("targets a graduation window; its last year is yours")
            elif just_before and not graduates_by_january(posting, low):
                uncertain.append(f"for the class of {year}; you graduate {me.graduation}")
            elif states_year(posting, broken):
                reasons.append(f"targets graduates between {window}; you graduate {me.graduation}")
            else:
                uncertain.append("targets a graduation window, but doesn't state its year")
    if fields.work_authorization == "clearance_required":
        uncertain.append("requires a security clearance")
    elif fields.work_authorization == "us_citizen_required":
        if me.work_authorization is None:
            uncertain.append("requires US citizenship; set work_authorization in preferences.yaml")
        elif (
            me.work_authorization == "work_authorized"
            and _US_PERSON.search(_NOT_AN_OFFER.sub(" ", posting))
            and not _CITIZENS_ONLY.search(posting)
        ):
            uncertain.append("open to US citizens and permanent residents only")
        elif me.work_authorization != "us_citizen" and not _asks_for_citizens(posting):
            uncertain.append("read as requiring US citizenship, but the posting doesn't say so")
        elif me.work_authorization == "needs_sponsorship" and _EXPORT_LICENSE.search(posting):
            uncertain.append("open to others only with an export authorization from the government")
        elif me.work_authorization != "us_citizen":
            reasons.append(f"requires US citizenship; your setting is {me.work_authorization}")


#: The usual ITAR paragraph: "... or be eligible to obtain the required authorizations from the U.S.
#: Department of State". Few get one, so the job is shown with a note, not as open (CH-371).
_EXPORT_LICENSE = re.compile(
    r"\bor (?:\(\w+\) )?(?:(?:be|is|are|otherwise|must|who|you) )*eligible to "
    r"(?:obtain|receive)\b[^.\n]{0,60}"
    r"(?<!access )\bauthorizations?\b",  # a "DOE Q access authorization" is a clearance
    re.I,
)
_OR_REMOTE = re.compile(r"\bor\s+(?:work\s+)?(?:fully|100%|entirely)\s+remote(?:ly)?\b", re.I)
_HYBRID_ROLE = re.compile(
    r"\bhybrid (?:role|position|work|schedule|job)\b|\b(?:role|position|job) is hybrid\b"
    r"|^Workplace: hybrid\b",
    re.I | re.M,
)
#: Said of the job itself, not "remote teams", "remote sensing" or "remote job scams".
_REMOTE_JOB = re.compile(
    r"\b(?:fully|100%|entirely)[ -]remote\b(?! sens)"
    r"|\bthis (?:is|will be) an? (?:[\w-]+ ){0,2}remote (?:position|role|job)\b",
    re.I,
)
_DENIED = re.compile(r"\b(?:not|no|never|nor|cannot|without)\b|n['\u2019]t\b", re.I)
#: The same right behind the words: "Hybrid work is not available", "hybrid after one year", but not
#: "a hybrid role, and visa sponsorship is not available".
_DENIED_AFTER = re.compile(
    r"(?:\s+(?:work\w*|options?|arrangements?|schedules?|roles?|positions?|jobs?))?\s+(?:"
    r"(?:(?:is|are|can|will|do|does)\s*)?(?:not|never|no longer|cannot be|n['\u2019]t)\s+"
    r"(?:\w+\s+){0,2}?(?:available|accept\w*|possible|offer\w*|allow\w*|permit\w*|options?|support\w*|consider\w*|approv\w*|grant\w*)\b"
    r"|(?:is |are )?unavailable\b"
    r"|(?:\w+ )?after (?:your |the )?(?:first |one |two |six |\d+ )(?:\w+ )?(?:months?|years?)\b)",
    re.I,
)


def _affirmed(pattern: re.Pattern[str], posting: str) -> bool:
    """Say whether a posting says what `pattern` finds, and not that it isn't so.

    "This is not a fully remote role" stands on every posting of some companies (CH-371).
    """
    for found in pattern.finditer(posting):
        before = re.split(r"[.!?;\n]", posting[max(found.start() - 40, 0) : found.start()])[-1]
        behind = re.split(r"[.!?;\n]", posting[found.end() : found.end() + 80])[0]
        if not _DENIED.search(before + found[0]) and not _DENIED_AFTER.match(behind):
            return True
    return False


def _also_remote(
    constraints: HardConstraints, mode: str, location: str | None, posting: str
) -> str | None:
    """Return a note if a job read as hybrid is also listed as remote, and you accept remote.

    The model has one word for "hybrid in New York, or fully remote". The board must list "Remote"
    as a place of its own: "Boston, MA (Hybrid Remote)" offers nothing (CH-349).
    """
    if mode != "hybrid" or not constraints.remote_ok:
        return None
    if _affirmed(_OR_REMOTE, posting):
        return "read as hybrid, but the posting also offers fully remote"
    apart = [place for place in parse_places([location or ""]) if place.city is None]
    if any(place.remote and "hybrid" not in place.text.lower() for place in apart):
        return f"read as hybrid, but it is listed as {location}"
    return None


def apply_filters(
    job: Job,
    fields: JobFields | None,
    constraints: HardConstraints,
    eligibility: Eligibility | None = None,
    aliases: Mapping[str, str] | None = None,
    listed_at: str | None = None,
) -> FilterResult:
    """Check `job` against `constraints`. `fields` are the extracted facts, if any.

    `listed_at` is where the job boards say it is, when that is more than `job.location`.
    """
    constraints = _with_plain_places(constraints)
    location = listed_at or job.location
    reasons: list[str] = []
    uncertain: list[str] = []
    excluded = {company_key(name, aliases) for name in constraints.excluded_companies}
    if company_key(job.company.name, aliases) in excluded:
        reasons.append(f"company {job.company.name} is on your excluded list")
    elif merged := names_of(job.company) & excluded:  # merging said they are one employer (CH-280)
        old = ", ".join(sorted(merged))
        reasons.append(f"company {job.company.name} includes '{old}', on your excluded list")
    bad_words, loose_hits = _title_matches(constraints.excluded_title_words, job.title)
    if bad_words:
        reasons.append(f"title contains excluded word(s): {', '.join(bad_words)}")
    # A wrong hard filter hides a job silently, so a loose match only raises a flag.
    uncertain.extend(loose_hits)
    places = (
        list(fields.locations) if fields and fields.locations else ([location] if location else [])
    )
    mode = fields.remote if fields else "unknown"
    switched_off = _mode_switched_off(constraints, mode)
    if (
        switched_off
        and mode == "onsite"
        and constraints.hybrid_ok
        and _affirmed(_HYBRID_ROLE, job.raw_text or "")
    ):
        uncertain.append("read as onsite, but the posting calls it hybrid")
        mode, switched_off = "hybrid", None
    if switched_off:
        # The model has one word for "New York, NY; Remote", so the office may be a choice (CH-312).
        listed = parse_places([*places, location or ""])
        offices = [place.text for place in listed if not place.remote and place.city]
        choice = mode == "remote" and any(place.remote for place in listed) and offices
        if choice and constraints.locations and _location_ok(constraints, offices, None)[0]:
            uncertain.append(
                f"{switched_off}, but it also lists {', '.join(dict.fromkeys(offices))}"
            )
        else:
            also = _also_remote(constraints, mode, location, job.raw_text or "")
            (uncertain if also else reasons).append(also or switched_off)  # not the place as well
    else:
        ok, why = _location_ok(constraints, places, fields, location, job.title or "")
        if ok is False:
            also = _also_remote(constraints, mode, location, job.raw_text or "") or _office_there(
                job, constraints
            )
            (uncertain if also else reasons).append(also or why)
        elif ok is None:
            uncertain.append(why)
    if mode == "unknown" and not (
        constraints.remote_ok and constraints.hybrid_ok and constraints.onsite_ok
    ):
        uncertain.append("whether the job is remote, hybrid, or onsite wasn't stated")
    if constraints.min_salary_usd is not None:
        ok, why = _pay_ok(constraints.min_salary_usd, fields, job.raw_text or "")
        if ok is False:
            reasons.append(why)
        elif ok is None:
            uncertain.append(why)
    me = eligibility or Eligibility()
    posting = f"{job.title}\n{job.raw_text}" if job.raw_text else ""
    # Thousands of spaces or empty lines in a row would keep the patterns busy for hours (CH-351).
    posting = re.sub(r"\n[ \n]{2,}", "\n\n", re.sub(r"[^\S\n]+", " ", posting))
    _eligibility(fields, me, reasons, uncertain, posting)
    if (
        fields is not None
        and fields.visa_sponsorship == "no"
        and me.work_authorization == "needs_sponsorship"
        and not says_country(fields, job.location)
    ):  # "Remote", without a country
        uncertain.append("the posting won't sponsor a work visa, and doesn't say for which country")
    if constraints.hide_no_visa_abroad and fields is not None:
        flag = visa_flag(fields, job.location, me.work_rights)
        if flag is not None and flag.posting_refuses:  # known facts only; "not stated" passes
            why = f"{flag.text[0].lower()}{flag.text[1:]}"
            if me.work_rights is None:  # where you can work isn't known either (CH-284)
                uncertain.append(f"{why}; set work_rights in preferences.yaml")
            else:
                reasons.append(why)
    return FilterResult(not reasons, reasons, uncertain)


def assess_filters(
    session: Session,
    job: Job,
    constraints: HardConstraints,
    eligibility: Eligibility | None = None,
    aliases: Mapping[str, str] | None = None,
) -> Assessment:
    """Run the filters on `job` and save the result (replacing any earlier one)."""
    saved = job.structured_fields.get("fields")
    fields = JobFields.model_validate(saved) if saved else None
    listed_at = listed_places(session, job)
    result = apply_filters(job, fields, constraints, eligibility, aliases, listed_at)
    assessment = session.scalars(select(Assessment).where(Assessment.job_id == job.id)).first()
    if assessment is None:
        assessment = Assessment(job_id=job.id)
        session.add(assessment)
    assessment.filter_passed = result.passed
    assessment.filter_results = {"reasons": result.reasons, "uncertain": result.uncertain}
    session.commit()
    return assessment


#: Words in a listed location that may mean the job can be done from your places (CH-216).
_REMOTE_HINTS = re.compile(
    r"remote|hybrid|anywhere|work from home|distributed|flexible|multiple|various|nationwide"
    r"|worldwide|global|north america|americas|emea|apac",
    re.I,
)


def prefilter(
    session: Session,
    job: Job,
    constraints: HardConstraints,
    aliases: Mapping[str, str] | None = None,
) -> Assessment | None:
    """Rule a job out *before* any model reads it, from its title, company and listed location.

    Returns the saved failing `Assessment`, or None when the job must be read first. Only
    the cheap, certain rules run: an excluded company, an excluded title word, and a listed
    location that is outside every wanted place and doesn't mention remote or hybrid. Anything
    unsure passes on to extraction, so a good job is never dropped for a guess.
    """
    constraints = _with_plain_places(constraints)
    location = listed_places(session, job) or ""
    pre = constraints.model_copy(update={"min_salary_usd": None, "hide_no_visa_abroad": False})
    # A place is final only when both sides are "City, Region" shaped: a bare "Munich" for a wanted
    # "Germany" is a guess, and a model may find the posting is remote.
    # "Austin, Texas, United States" names one, and "United States" may be anywhere in it.
    listed = parse_places([location])
    sure = all(
        (place.city or place.region) and place.country and "," in place.text for place in listed
    ) and all("," in wanted for wanted in constraints.locations)
    # A title may say more than the one place a board lists: "(Remote)", "(NYC or SF)" (CH-343).
    names = {n for w in constraints.locations for n in (_city(w), *_metro_names(_city(w)))}
    told = _REMOTE_TITLE.search(job.title) or _says(names, place_key(job.title))
    # Greenhouse has no field for it: the board names the head office, and the text says remote.
    told = told or (constraints.remote_ok and _affirmed(_REMOTE_JOB, job.raw_text or ""))
    if not listed or not sure or told or _REMOTE_HINTS.search(location):
        pre = pre.model_copy(update={"locations": []})
    result = apply_filters(job, None, pre, None, aliases, location)
    assessment = session.scalars(select(Assessment).where(Assessment.job_id == job.id)).first()
    if result.passed:
        if assessment is not None and not assessment.filter_passed:
            # An earlier run ruled this unread job out, but today's rules don't. Drop the old
            # reason now: a model may not get to the job for days (daily cap) (CH-223).
            assessment.filter_passed = True
            assessment.filter_results = {"reasons": [], "uncertain": result.uncertain}
            session.commit()
        return None
    if assessment is None:
        assessment = Assessment(job_id=job.id)
        session.add(assessment)
    assessment.filter_passed = False
    assessment.filter_results = {"reasons": result.reasons, "uncertain": [], "prefiltered": True}
    session.commit()
    return assessment
