"""Does one line hold several places or companies? For the rules form and the conversation.

Saved as one item, it would match nothing, and the jobs in both places would be hidden.
"""

from __future__ import annotations

import re

from careerhub.modules.jobs.places import city_country, parse_place, place_key, state_code

#: What may follow the comma in one company's name: "Acme, Inc.", "Acme, B.V."
_LEGAL = re.compile(
    r"(?:inc|incorporated|llc|ltd|limited|corp|corporation|co|company|lp|llp|pllc|plc|pc|pbc|gmbh"
    r"|sas|sarl|sl|oy|oyj|kk|kg|ag|sa|se|nv|bv|ab|as|srl|spa|na|the|(?:pte|pvt|pty)\s*(?:ltd|limited)?)",
    re.IGNORECASE,
)
#: Names with commas of their own: "Skadden, Arps, ... and Flom", "University of X, Berkeley".
_ONE_NAME = re.compile(r"&|\band\b|\buniversity\b", re.IGNORECASE)
#: Said beside a place, and no place itself.
_BESIDE = re.compile(r"(?:remote|hybrid|on-?\s?site|\d{5}(?:-\d{4})?|.*\bbay area)", re.IGNORECASE)


#: Places with a joining word in their own name, and two cities that are one place.
_ONE_PLACE = re.compile(
    r"trinidad and tobago|newfoundland and labrador|bosnia and herzegovina|antigua and barbuda"
    r"|turks and caicos.*|(?:st|saint) (?:kitts and nevis|vincent and the grenadines)|tyne and wear"
    r"|brighton and hove|sao tome and principe|dumfries and galloway|perth and kinross"
    r"|dallas fort worth|minneapolis (?:and )?(?:st|saint) paul|raleigh (?:and )?durham.*"
)
#: Cities that share their name with others, so the list of well-known cities leaves them out.
_MANY_OF_THAT_NAME = frozenset({"portland", "cambridge", "columbus", "richmond", "aurora"})
_SHORT = frozenset({"nyc", "sf", "la", "dc"})


def _states_named(item: str) -> int:
    """Count the towns that each name their state: two in "Waltham, MA and Burlington, MA"."""
    codes = re.findall(r"\w{3,}[\s,]+([A-Z]{2})\b", item)
    return sum(state_code(code) is not None for code in codes)


def _joined(item: str) -> bool:
    """Say whether words or signs join places: "Boston & Austin", "California and Texas"."""
    parts = [p.strip() for p in re.split(r"\s+(?:and|or)\s+|\s*[&/|+]\s*", item, flags=re.I)]
    whole = " ".join(re.findall(r"\w+", place_key(item)))
    if len(parts) < 2 or not all(parts) or _ONE_PLACE.fullmatch(whole):
        return False
    heads = [part.split(",")[0].strip() for part in parts]
    if any(_BESIDE.fullmatch(head) for head in heads):
        return False  # "Boston / Remote"
    if any(city_country(head) or place_key(head) in _SHORT for head in heads):
        return True
    places = [parse_place(head) for head in heads]
    return all(place.region or place.country for place in places)


def looks_like_several(name: str, item: str) -> bool:
    """Say whether what should be one place or company holds several (CH-314, CH-338).

    Saved as one place, "Boston, New York, Austin" would hide the jobs in Boston. "Boston, MA, USA",
    "Rochester, New York" and "Acme, Inc." are one item each. "Austin and Denver" is two, but
    "Trinidad and Tobago" and "Smith and Sons" are one.
    """
    if name in ("locations", "excluded_companies") and ";" in item:
        return True
    if name == "locations" and _states_named(item) > 1:
        return True
    if name == "locations" and _joined(item):
        return True
    first, *rest = [part.strip() for part in item.split(",") if part.strip()] or [""]
    if name == "excluded_companies":
        plain = (re.sub(r"[./]", "", part) for part in rest)
        return not _ONE_NAME.search(item) and any(not _LEGAL.fullmatch(part) for part in plain)
    if name != "locations":
        return False
    metro = {"new york", "new york city", "nyc", "brooklyn", "manhattan", "queens", "bronx"}
    one = place_key(first)
    for part in rest:
        two = place_key(part)
        same = one == two or {one, two} <= metro
        if city_country(part) is None or _BESIDE.fullmatch(part) or same:
            continue
        a_region = state_code(part) is not None or parse_place(part).country is not None
        if city_country(first) or not a_region:  # but "Rochester, New York" is one place
            return True
    if len(rest) == 1 and one != place_key(rest[0]) and len(rest[0]) > 2:
        if city_country(first) and place_key(rest[0]) in _MANY_OF_THAT_NAME:
            return True  # "Seattle, Portland"
        here, there = parse_place(first), parse_place(rest[0])
        if here.city is None and there.city is None and one != "ontario":  # a city in California
            # "California, Texas" and "Germany, France", but not "Georgia, United States"
            return bool(here.region) == bool(there.region)
    return False
