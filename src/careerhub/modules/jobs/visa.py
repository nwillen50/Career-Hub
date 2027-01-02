"""Work-visa flags for jobs abroad (CH-122). Advice only.

A job in a country where the user cannot already work (`work_rights` in preferences.yaml) gets a
flag in words: "Needs a work visa for Germany: sponsors visas", "...: won't sponsor", or
"...: sponsorship not stated". A remote job open to a country the user can work in gets no flag,
and neither does a place whose country can't be read. If `work_rights` is not set, every country
gets the flag, because Career Hub can't tell which are the user's own. Career Hub never says which
visa the user qualifies for and links nothing: this is a pointer to check, not legal guidance.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.places import (
    COUNTRY_NAMES,
    REGION_MEMBERS,
    Place,
    city_country,
    parse_places,
    place_key,
)


@dataclass(frozen=True)
class VisaFlag:
    """The flag text, and whether the posting itself rules out someone without the right to work."""

    text: str
    #: True only when the posting says it won't sponsor or needs an existing right to work.
    posting_refuses: bool


def foreign_countries(places: list[Place], work_rights: Collection[str] | None) -> list[str]:
    """Return the countries of `places` where the user cannot already work (empty if one is fine).

    If any place is somewhere the user can work, nothing is foreign: they could take that one.
    """
    rights = set(work_rights or [])
    countries: list[str] = []
    for place in places:
        # "San Francisco" alone says its country; "Cambridge" doesn't, and is never guessed.
        country = place.country or (city_country(place.city) if not place.region else None)
        if country is None:
            continue
        if country in rights:
            return []
        if country not in countries:
            countries.append(country)
    return countries


def says_country(fields: JobFields | None, location: str | None) -> bool:
    """Say whether the posting or the board names a place whose country or region can be read."""
    places = parse_places([*(fields.locations if fields else []), location or ""])
    return any(
        place.country or place.region or (place.city and city_country(place.city))
        for place in places
    )


def _region_flag(
    fields: JobFields | None, places: list[Place], work_rights: Collection[str] | None
) -> VisaFlag | None:
    """Return the flag for a job open only in a region where you can't work: "Remote - Europe"."""
    rights = set(work_rights or [])
    if not rights or not places or any(place.region not in REGION_MEMBERS for place in places):
        return None
    regions = list(dict.fromkeys(place.region for place in places))  # the board says it again
    if any(place.country for place in places) or any(
        rights & REGION_MEMBERS[r] for r in regions if r
    ):
        return None
    needs_right = bool(fields and fields.work_authorization == "local_right_to_work_required")
    refuses = needs_right or bool(fields and fields.visa_sponsorship == "no")
    return VisaFlag(f"Needs a right to work in {' or '.join(filter(None, regions))}", refuses)


def visa_flag(
    fields: JobFields | None, location: str | None, work_rights: Collection[str] | None
) -> VisaFlag | None:
    """Return the flag for a job, or None when it needs none."""
    texts = list(fields.locations) if fields and fields.locations else [location or ""]
    # The text may name only the office abroad of a job the board lists in several (CH-290).
    offices = parse_places([location or ""])
    places = parse_places(texts)
    # "Pune, IN" on the board is the "Pune, India" of the text, not a second office in Indiana.
    known = {place_key(place.city) for place in places if place.city and place.country}
    # One listed place counts too: the text may say only "our Berlin office" (CH-312).
    places += [o for o in offices if not o.city or place_key(o.city) not in known]
    countries = foreign_countries(places, work_rights)
    if not countries:
        return _region_flag(fields, places, work_rights)
    names = " or ".join(COUNTRY_NAMES.get(code, code) for code in countries)
    sponsorship = fields.visa_sponsorship if fields else "unknown"
    needs_right = bool(fields and fields.work_authorization == "local_right_to_work_required")
    if fields is None:  # its place alone ruled it out, so no model read it (CH-366)
        detail = "the posting hasn't been read"
    elif needs_right:
        detail = "requires an existing right to work there"
    elif sponsorship == "yes":
        detail = "sponsors visas"
    elif sponsorship == "no":
        detail = "won't sponsor"
    else:
        detail = "sponsorship not stated"
    return VisaFlag(f"Needs a work visa for {names}: {detail}", needs_right or sponsorship == "no")
