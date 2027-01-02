"""Read a job's location text into city, region, and country (CH-120). No model call, no network.

`parse_place("Munich, DE")` gives `Place(city="Munich", region=None, country="DE")`. Countries are
ISO 3166 two-letter codes. Whatever cannot be read with confidence keeps its original text and an
unknown country: this never guesses. "DE", "CA" and similar codes are both a country and a US state
or Canadian province; a code after a city is read as a state unless the city is a well-known city
elsewhere ("Munich, DE" is Germany, "Wilmington, DE" is Delaware).

The original text is always kept in `Place.text`; nothing is stored or changed on the job.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

from careerhub.core.search import NO_DECOMPOSITION, fold

#: ISO code -> common names (lowercase). The first name is shown to people.
COUNTRIES: dict[str, tuple[str, ...]] = {
    "US": ("united states", "usa", "u.s.a.", "u.s.", "us", "america", "united states of america"),
    "CA": ("canada",),
    "GB": ("united kingdom", "uk", "u.k.", "great britain", "england", "scotland", "wales", "gb"),
    "IE": ("ireland",),
    "DE": ("germany", "deutschland"),
    "FR": ("france",),
    "ES": ("spain", "espana", "españa"),
    "IT": ("italy", "italia"),
    "NL": ("netherlands", "the netherlands", "holland"),
    "BE": ("belgium",),
    "CH": ("switzerland",),
    "AT": ("austria", "österreich"),
    "SE": ("sweden",),
    "NO": ("norway",),
    "DK": ("denmark",),
    "FI": ("finland",),
    "PL": ("poland",),
    "PT": ("portugal",),
    "CZ": ("czech republic", "czechia"),
    "RO": ("romania",),
    "UA": ("ukraine",),
    "EE": ("estonia",),
    "LT": ("lithuania",),
    "LV": ("latvia",),
    "GR": ("greece",),
    "TR": ("turkey", "türkiye"),
    "IL": ("israel",),
    "AE": ("united arab emirates", "uae"),
    "SA": ("saudi arabia",),
    "EG": ("egypt",),
    "ZA": ("south africa",),
    "NG": ("nigeria",),
    "KE": ("kenya",),
    "IN": ("india",),
    "PK": ("pakistan",),
    "BD": ("bangladesh",),
    "CN": ("china",),
    "HK": ("hong kong",),
    "TW": ("taiwan",),
    "JP": ("japan",),
    "KR": ("south korea", "korea"),
    "SG": ("singapore",),
    "MY": ("malaysia",),
    "TH": ("thailand",),
    "VN": ("vietnam",),
    "ID": ("indonesia",),
    "PH": ("philippines",),
    "AU": ("australia",),
    "NZ": ("new zealand",),
    "MX": ("mexico", "méxico"),
    "BR": ("brazil", "brasil"),
    "AR": ("argentina",),
    "CL": ("chile",),
    "CO": ("colombia",),
    "PE": ("peru",),
}
#: Code -> display name.
COUNTRY_NAMES = {code: names[0].title() for code, names in COUNTRIES.items()}
COUNTRY_NAMES.update({"US": "United States", "GB": "United Kingdom", "AE": "United Arab Emirates"})
_BY_NAME = {name: code for code, names in COUNTRIES.items() for name in names if name != "us"}

US_STATES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california",
    "CO": "colorado", "CT": "connecticut", "DE": "delaware", "DC": "district of columbia",
    "FL": "florida", "GA": "georgia", "HI": "hawaii", "ID": "idaho", "IL": "illinois",
    "IN": "indiana", "IA": "iowa", "KS": "kansas", "KY": "kentucky", "LA": "louisiana",
    "ME": "maine", "MD": "maryland", "MA": "massachusetts", "MI": "michigan", "MN": "minnesota",
    "MS": "mississippi", "MO": "missouri", "MT": "montana", "NE": "nebraska", "NV": "nevada",
    "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico", "NY": "new york",
    "NC": "north carolina", "ND": "north dakota", "OH": "ohio", "OK": "oklahoma", "OR": "oregon",
    "PA": "pennsylvania", "RI": "rhode island", "SC": "south carolina", "SD": "south dakota",
    "TN": "tennessee", "TX": "texas", "UT": "utah", "VT": "vermont", "VA": "virginia",
    "WA": "washington", "WV": "west virginia", "WI": "wisconsin", "WY": "wyoming",
}  # fmt: skip
CA_PROVINCES = {
    "AB": "alberta", "BC": "british columbia", "MB": "manitoba", "NB": "new brunswick",
    "NL": "newfoundland and labrador", "NS": "nova scotia", "NT": "northwest territories",
    "NU": "nunavut", "ON": "ontario", "PE": "prince edward island", "QC": "quebec",
    "SK": "saskatchewan", "YT": "yukon",
}  # fmt: skip
#: Well-known cities outside the US, to read "Munich, DE" as Germany rather than Delaware.
FOREIGN_CITIES = {
    "tbilisi": "GE", "batumi": "GE",
    "berlin": "DE", "munich": "DE", "hamburg": "DE", "frankfurt": "DE", "cologne": "DE",
    "london": "GB", "manchester": "GB", "edinburgh": "GB", "dublin": "IE", "paris": "FR",
    "madrid": "ES", "barcelona": "ES", "amsterdam": "NL", "zurich": "CH", "stockholm": "SE",
    "copenhagen": "DK", "oslo": "NO", "helsinki": "FI", "warsaw": "PL", "tel aviv": "IL",
    "toronto": "CA", "vancouver": "CA", "montreal": "CA", "bangalore": "IN", "bengaluru": "IN",
    "mumbai": "IN", "hyderabad": "IN", "tokyo": "JP", "singapore": "SG", "sydney": "AU",
    "pune": "IN", "chennai": "IN", "gurgaon": "IN", "gurugram": "IN", "noida": "IN",
    "kolkata": "IN", "new delhi": "IN", "herzliya": "IL", "haifa": "IL", "jerusalem": "IL",
    "stuttgart": "DE", "bogota": "CO", "medellin": "CO",
    "melbourne": "AU", "sao paulo": "BR", "mexico city": "MX", "dubai": "AE", "seoul": "KR",
    "prague": "CZ", "lisbon": "PT", "milan": "IT", "budapest": "HU", "bucharest": "RO",
    "krakow": "PL", "brussels": "BE", "istanbul": "TR", "manila": "PH", "taipei": "TW",
    "hong kong": "HK", "shanghai": "CN", "beijing": "CN", "shenzhen": "CN", "kyoto": "JP",
    "osaka": "JP", "bangkok": "TH", "jakarta": "ID", "kuala lumpur": "MY", "buenos aires": "AR",
    "lagos": "NG", "nairobi": "KE", "auckland": "NZ", "brisbane": "AU",
}  # fmt: skip
#: Large US cities whose name alone says the country (none shares it with a big city elsewhere).
#: The well-known ones, by state: a board often writes "Boston" alone.
CITIES_OF = {
    "NY": ("new york", "new york city", "nyc", "brooklyn"),
    "CA": ("san francisco", "san francisco bay area", "bay area", "los angeles", "san diego",
           "palo alto", "mountain view", "menlo park", "sunnyvale", "cupertino", "redwood city",
           "oakland"),
    "WA": ("seattle",), "IL": ("chicago",), "MA": ("boston",), "CO": ("denver",),
    "TX": ("austin", "houston", "dallas"), "GA": ("atlanta",), "FL": ("miami",), "AZ": ("phoenix",),
    "PA": ("philadelphia", "pittsburgh"), "MI": ("detroit",), "MN": ("minneapolis",),
    "TN": ("nashville",), "NC": ("raleigh",), "UT": ("salt lake city",), "DC": ("washington dc",),
}  # fmt: skip
US_CITIES = frozenset(city for cities in CITIES_OF.values() for city in cities)
#: Regions bigger than a country, kept as the region with no country.
REGIONS = {
    "eu": "EU", "europe": "Europe", "emea": "EMEA", "apac": "APAC", "latam": "LATAM",
    "north america": "North America", "americas": "Americas", "worldwide": "Worldwide",
    "global": "Worldwide", "anywhere": "Worldwide",
}  # fmt: skip

#: The most places kept for one job (a few postings list every office of a large company).
MAX_PLACES = 60
_EUROPE = frozenset(
    "GB IE DE FR ES IT NL BE CH AT SE NO DK FI PL PT CZ RO UA EE LT LV GR".split()
    + "HU BG HR SK SI LU CY MT IS LI".split()
)
_LATIN_AMERICA = frozenset("MX BR AR CL CO PE".split())
#: The countries of each region that isn't the whole world.
REGION_MEMBERS = {
    "EU": _EUROPE,
    "Europe": _EUROPE,
    "EMEA": _EUROPE | frozenset("TR IL AE SA EG ZA NG KE".split()),
    "APAC": frozenset("IN PK BD CN HK TW JP KR SG MY TH VN ID PH AU NZ".split()),
    "LATAM": _LATIN_AMERICA,
    "North America": frozenset(("US", "CA", "MX")),
    "Americas": _LATIN_AMERICA | {"US", "CA"},
}
_SPLIT_PLACES = re.compile(r"\s*(?:;|\||\n| / | or )\s*")
_REMOTE = re.compile(r"(?i)\b(remote|work from home|wfh|distributed)\b")
#: Said next to a place but not part of it: "Boston, MA (Hybrid)", "New York, NY 10001".
_NOT_A_PLACE = re.compile(
    r"(?i)\b(?:hybrid|on-?\s?site|in[- ]office|in[- ]person|\d{5}(?:-\d{4})?)\b"
)


@dataclass(frozen=True)
class Place:
    """One place. `text` is the original; `country` is an ISO code or None when unknown."""

    text: str
    city: str | None = None
    region: str | None = None
    country: str | None = None
    remote: bool = False


def _clean(text: str) -> str:
    return " ".join(text.replace(" ", " ").split())


def _country_of(part: str) -> str | None:
    """Return the ISO code if `part` is a country name or a two-letter country code."""
    low = part.lower().strip(". ")
    if low in _BY_NAME:
        return _BY_NAME[low]
    if len(low) == 2 and low.upper() in COUNTRIES:
        return low.upper()
    return None


def _state_code(part: str) -> str | None:
    """Return the US state code for a state name or abbreviation, else None."""
    low = part.lower().strip(". ")
    for code, name in US_STATES.items():
        if low == name or part.strip(". ") == code:
            return code
    return None


def _province_code(part: str) -> str | None:
    """Return the Canadian province code for a name or abbreviation, else None."""
    low = part.lower().strip(". ")
    for code, name in CA_PROVINCES.items():
        if low == name or part.strip(". ") == code:
            return code
    return None


#: Words before a state's name that make a part of it, or a town called after it: no city.
_PART_OF = frozenset(
    "north south east west northern southern eastern western central upstate downstate downtown "
    "greater metro baja rural coastal mid upper lower fort port mount lake new".split()
)


def _city_and_state(text: str) -> tuple[str, str] | None:
    """Read a place typed without its comma: "Boston MA", "Boston Massachusetts" (CH-341).

    Taken for one long city name, it matched no job, and every job in Boston was hidden.
    """
    words = text.split()
    for count in (2, 1):  # "Durham North Carolina" before "Durham Carolina"
        city, last = " ".join(words[:-count]), " ".join(words[-count:])
        # "de" in "Praia de" is no Delaware, but "boston ma" is all in small letters.
        written = last.upper() if len(last) == 2 and text.islower() else last
        code = _state_code(written) if len(last) > 2 or written.isupper() else None
        if not city or code is None or FOREIGN_CITIES.get(city.lower()) == code:
            continue
        if (last.upper() in COUNTRIES or code == "GA") and code != "CA":
            if city_country(city) != "US":
                continue  # "Leipzig DE" and "Tbilisi Georgia" may not be in the US
        if len(last) > 2 and (words[0].lower() in _PART_OF or code in ("NY", "WA")):
            continue  # "Northern California", "Port Washington"
        return city, code
    return None


def parse_place(text: str) -> Place:
    """Read one location string. Unreadable parts are left out, never guessed."""
    original = _clean(text)
    if not original:
        return Place(original)
    remote = bool(_REMOTE.search(original))
    rest = _NOT_A_PLACE.sub(" ", _REMOTE.sub(" ", original))
    rest = re.sub(r"[()\[\]]|\s[-–—]\s", ",", rest).strip("-–—, ")
    parts = [p.strip() for p in re.split(r",", rest) if p.strip()]
    if remote:
        return _parse_remote(original, parts)
    if not parts:
        return Place(original)
    # Region wording alone ("Europe", "EMEA") is a region without a country.
    if len(parts) == 1 and parts[0].lower() in REGIONS:
        return Place(original, region=REGIONS[parts[0].lower()])
    alone = parts[-1].replace(".", "")  # "US" and "UK" are countries, "CA" and "DE" states too
    named = len(parts) > 1 or len(alone) > 2 or _state_code(alone.upper()) is None
    country = _country_of(alone if len(parts) == 1 else parts[-1]) if named else None
    if len(parts) == 1:
        only = parts[0]
        if country:
            return Place(original, country=country)
        if (state := _state_code(only)) is not None and len(only) > 2:
            return Place(original, region=state, country="US")
        if (found := _city_and_state(only)) is not None:
            return Place(original, city=found[0], region=found[1], country="US")
        return Place(original, city=only if only.lower() not in REGIONS else None)
    city, last = parts[0], parts[-1]
    ambiguous = len(last) == 2 and last.upper() in COUNTRIES and last.upper() != "US"
    if ambiguous:
        foreign = FOREIGN_CITIES.get(city.lower())
        state, province = _state_code(last), _province_code(last)
        if foreign == last.upper() or (state is None and province is None):
            return Place(original, city=city, country=last.upper())
        if state and not province:
            return Place(original, city=city, region=state, country="US")
        return Place(original, city=city, region=province or state, country=None)
    if country:
        whole = (_state_code(city) if country == "US" else _province_code(city)) or ""
        a_city = ("", "NY", "WA")  # "New York, USA" and "Washington, USA" are the cities
        if len(parts) == 2 and len(city) > 2 and country in ("US", "CA") and whole not in a_city:
            return Place(original, region=whole, country=country)
        region = parts[1] if len(parts) > 2 else None
        return Place(original, city=city, region=region, country=country)
    state, province = _state_code(last), _province_code(last)
    if state:
        return Place(original, city=city, region=state, country="US")
    if province:
        return Place(original, city=city, region=province, country="CA")
    return Place(original, city=city)


def _is_abroad(code: str, others: list[str]) -> bool:
    """Say whether a code that is also a state's is a country, by the other parts of the place.

    "Toronto, ON, CA", "Bangalore, Karnataka, IN" and "CA, Canada" are abroad.
    """
    return any(
        code in (city_country(part), _BY_NAME.get(part.lower()))
        or (code == "CA" and _province_code(part) is not None)
        for part in others
    )


def names_no_place(text: str) -> bool:
    """Say whether a location only tells how the work is done: "Remote", "Hybrid", "On-site"."""
    return not re.search(r"\w", _NOT_A_PLACE.sub("", _REMOTE.sub("", text)))


def _parse_remote(original: str, parts: list[str]) -> Place:
    """Read "Remote", "Remote - EU", "Remote (Germany)", "Remote, US"."""
    for part in parts:
        if part.lower() in REGIONS:
            return Place(original, region=REGIONS[part.lower()], remote=True)
        code = _country_of(part)
        if code and len(part) == 2 and code != "US" and _state_code(part):
            if not _is_abroad(code, [other for other in parts if other is not part]):
                # "Denver, CO (Remote)", "Remote (CA, NY)" (CH-343)
                return Place(original, region=_state_code(part), remote=True)
        if code:
            return Place(original, country=code, remote=True)
        if (state := _state_code(part)) is not None and len(part) > 2:
            return Place(original, region=state, country="US", remote=True)
    return Place(original, remote=True)


def join_places(names: Iterable[object], remote: bool = False) -> str | None:
    """Join the places a source lists for one job into its location text ("Boston, MA; Remote").

    Every place counts: a job in San Francisco *and* New York must not be ruled out for the first
    (CH-278). Repeats and anything that isn't text are left out; None when nothing is left.
    """
    found: dict[str, str] = {}
    for name in names:
        if isinstance(name, str) and name.strip():
            found.setdefault(name.strip().casefold(), name.strip())
    kept = list(found.values())
    remote = remote or any(_REMOTE.search(name) for name in kept)
    kept = kept[: MAX_PLACES - 1]
    if remote and not any(_REMOTE.search(name) for name in kept):  # also when it was cut off
        kept.append("Remote")
    return "; ".join(kept) or None


def parse_places(texts: Iterable[str]) -> list[Place]:
    """Read several location strings; a string listing several places ("A; B") is split first."""
    places = []
    for text in texts:
        lines = "\n".join(" ".join(line.split()) for line in (text or "").splitlines())
        for piece in _SPLIT_PLACES.split(lines):
            if piece.strip():
                places.append(parse_place(piece))
    return places


def drop_accents(text: str) -> str:
    """Lowercase `text` and drop Latin accents only: other scripts and symbols are unchanged.

    Unlike `fold`, "™" stays a symbol (not the letters "tm") and Japanese marks, which tell letters
    apart, are kept. Used for job titles (CH-224).
    """
    split = unicodedata.normalize("NFD", text.lower())
    kept = re.sub(r"[\u0300-\u036f]", "", split)
    return unicodedata.normalize("NFC", kept).translate(NO_DECOMPOSITION)


#: Short forms that begin many city names, and the word they stand for.
_SHORT_FORMS = {"st": "saint", "ste": "sainte", "ft": "fort", "mt": "mount"}
#: "D.C.", "L.A", single letters with dots between them, read as one word.
_INITIALS = re.compile(r"\b(?:[a-z]\.)+[a-z]\b\.?")
#: The okina (U+02BB) in Hawaiian names, and the apostrophe of a possessive ("St. John's").
_DROPPED = re.compile(r"\u02bb|['\u2018\u2019`](?=s\b)")


def place_key(text: str) -> str:
    """Return `text` spelled one way, only for comparing places (CH-223). Never shown.

    On top of `fold`, it treats dots, apostrophes and hyphens as spaces, drops invisible
    characters, and writes out short forms: "St. Louis" equals "Saint Louis", "Winston-Salem"
    equals "Winston Salem". Commas stay, so "Boston, MA" still reads as a city and its state.
    """
    visible = "".join(ch for ch in fold(text) if unicodedata.category(ch) != "Cf")
    joined = _DROPPED.sub("", _INITIALS.sub(lambda m: m[0].replace(".", "") + " ", visible))
    plain = re.sub(r"[-\u2010-\u2015\u2212.'\u2018\u2019`]", " ", joined)
    spelled = re.sub(r"\w+", lambda word: _SHORT_FORMS.get(word[0], word[0]), plain)
    return " ".join(spelled.split()).replace(" ,", ",")


def city_country(city: str | None) -> str | None:
    """Return the country of a well-known city, or None."""
    key = place_key(city or "")
    return "US" if key in US_CITIES else FOREIGN_CITIES.get(key)


def state_of_city(text: str) -> str | None:
    """Return the state of a well-known US city named in `text` ("Greater Boston Area"), or None."""
    key = place_key(text)
    for state, cities in CITIES_OF.items():
        if any(re.search(rf"(?<!\w){re.escape(city)}(?!\w)", key) for city in cities):
            return state
    return None


def state_code(region: str | None) -> str | None:
    """Return the code of a US state or Canadian province, for its name or its code.

    None also for any other region: "Bayern" and "Bavaria" are one place, and "Suffolk County" says
    nothing about the state, so a region that isn't on the list must never rule a place out.
    """
    plain = (region or "").replace(".", "").strip()
    return (_state_code(plain) or _province_code(plain)) if plain else None


def may_be_in(place: Place, country: str) -> bool:
    """Say whether `place` could be in `country`, as far as its text tells.

    "Springfield" doesn't say, so it could. "Europe" and "London" do say something: neither is in
    the United States, although no country was read. Nor is "San Francisco" in the United Kingdom.
    """
    if place.country is not None:
        return place.country == country
    if place.region is not None and place.region in REGION_MEMBERS:
        return country in REGION_MEMBERS[place.region]
    known = city_country(place.city)
    return known is None or known == country


def country_matches(wanted: str, places: Iterable[Place]) -> bool:
    """Say whether `wanted` ("Germany", "DE", "Munich, Germany") names a country some place is in.

    Only a wanted place that reads as a country (or a city plus its country) can match here; the
    caller still tries the older city matching. Remote places count for the country they name.
    """
    target = parse_place(wanted)
    if target.country is None:
        return False
    for place in places:
        if place.country != target.country:
            continue
        if target.city is not None and place_key(place.city or "") != place_key(target.city):
            continue
        if target.region is not None and place.region != target.region:
            continue
        return True
    return False
