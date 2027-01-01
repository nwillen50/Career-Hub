"""What the profile files contain, as validated models.

Both models reject unknown keys, so a typo like `locatoins:` is an error instead of a silently
ignored constraint. All of this is Personal data (PRD, privacy tiers).
"""

from __future__ import annotations

import re
from datetime import date, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from careerhub.core.names import resolve_aliases


class _Strict(BaseModel):
    """Base for the profile models: unknown keys are errors and objects are read-only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="before")
    @classmethod
    def _empty_is_not_set(cls, data: object) -> object:
        """Read "locations:" with nothing after it as not set, as the example file says (CH-364).

        YAML gives null for it, and one emptied line would otherwise stop the whole night.
        """
        if not isinstance(data, dict):
            return data
        return {key: v for key, v in data.items() if v is not None or key not in cls.model_fields}


class Education(_Strict):
    """One school the user attended or attends."""

    school: str
    degree: str
    #: Month of graduation (or expected graduation) as a date, e.g. 2027-05-01.
    graduation: date | None = None


#: The name in docs/examples/profile.md, which the user replaces with their own.
STARTER_NAME = "YOUR NAME"


class ProfileDoc(_Strict):
    """The contents of `profile.md`: front matter for fields, the body for free text."""

    name: str
    #: Nicknames and handles (for example "Nick", "nwillen50") removed from text sent to models.
    aliases: list[str] = Field(default_factory=list)
    education: list[Education] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    #: Interests the user states themselves (inferred ones are added later, with a proposal).
    interests: list[str] = Field(default_factory=list)
    #: The Markdown after the front matter: anything the user wants Career Hub to know.
    about: str = ""

    @property
    def has_real_name(self) -> bool:
        """Say whether there is a name to remove from what a model reads (CH-319).

        Without one, nothing about the user may be sent: their resume would go out with it.
        """
        return self.name.strip().upper() not in ("", STARTER_NAME)


class HardConstraints(_Strict):
    """Rules a job must satisfy; jobs that break one are filtered out before scoring."""

    #: Places the user will work, e.g. ["New York, NY", "Boston, MA"]. Empty means anywhere.
    locations: list[str] = Field(default_factory=list)
    #: A fully remote job passes from anywhere.
    remote_ok: bool = True
    #: A hybrid job passes only if it is in one of your locations (you'd go in some days).
    hybrid_ok: bool = True
    #: An onsite job passes only if it is in one of your locations.
    onsite_ok: bool = True
    min_salary_usd: int | None = Field(default=None, ge=0)
    excluded_companies: list[str] = Field(default_factory=list)
    #: Words that rule a job out when they appear in its title, e.g. ["intern", "senior"].
    excluded_title_words: list[str] = Field(default_factory=list)
    #: Other names for your places: {"New York, NY": ["the city", "Midtown"]}. Added to the
    #: built-in list (NYC, Manhattan, SF, Bay Area...). A name matches only as whole words.
    location_aliases: dict[str, list[str]] = Field(default_factory=dict)
    #: Hide a job abroad only when its posting says it won't sponsor or requires an existing
    #: right to work there. "Not stated" is never hidden (known facts only). Off by default.
    hide_no_visa_abroad: bool = False

    @field_validator("locations")
    @classmethod
    def _straight_quotes(cls, places: list[str]) -> list[str]:
        """Refuse curly quotes, as pasted from Word: YAML splits “Boston, MA” at the comma.

        The two halves match no job, so every job in the city would be hidden (CH-337).
        """
        if any(set(place) & set("\u201c\u201d\u201e") for place in places):
            raise ValueError("use straight quotes, as in 'Boston, MA'")
        return places


class Timeline(_Strict):
    """When the user wants to start work."""

    earliest_start: date | None = None
    latest_start: date | None = None


#: Where a citizen of the European Union can work without a visa.
EU_COUNTRIES = tuple(
    "AT BE BG CY CZ DE DK EE ES FI FR GR HR HU IE IT LT LU LV MT NL PL PT RO SE SI SK".split()
)

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
WEEKDAYS: tuple[Weekday, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _parse_time(value: str) -> time:
    if not _HHMM.match(value):
        raise ValueError("times must be 24-hour like 09:00")
    return time(int(value[:2]), int(value[3:]))


class DayHours(_Strict):
    """A working window within one day, as 24-hour HH:MM."""

    start: str = "09:00"
    end: str = "21:00"

    @model_validator(mode="after")
    def _check(self) -> DayHours:
        if _parse_time(self.start) >= _parse_time(self.end):
            raise ValueError("working hours must start before they end")
        return self

    @property
    def window(self) -> tuple[time, time]:
        """The window as (start, end) times."""
        return _parse_time(self.start), _parse_time(self.end)


class WorkingHours(_Strict):
    """When the plan may schedule things: one window for every day, with per-weekday changes."""

    start: str = "09:00"
    end: str = "21:00"
    #: Per-weekday overrides: {"sat": {"start": "11:00", "end": "17:00"}, "sun": "off"}. A day set
    #: to off (or null) gets nothing planned.
    weekdays: dict[Weekday, DayHours | None] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _fill_in_days(cls, data: object) -> object:
        """Give a weekday that sets only its start, or only its end, the other of every day."""
        if not isinstance(data, dict) or not isinstance(data.get("weekdays"), dict):
            return data
        usual = {name: data[name] for name in ("start", "end") if name in data}

        def filled(hours: object) -> object:
            if not isinstance(hours, dict):
                return hours
            whole = {**usual, **hours}
            if str(whole.get("start", "09:00")) < str(whole.get("end", "21:00")):
                return whole
            return hours  # "from 19:00", with usual hours to 18:00: until the default end

        days = {day: filled(hours) for day, hours in data["weekdays"].items()}
        return {**data, "weekdays": days}

    @field_validator("weekdays", mode="before")
    @classmethod
    def _days_off(cls, value: object) -> object:
        """Read `off`, `false`, and `null` as a day off (YAML turns a bare `off` into false)."""
        if isinstance(value, dict):
            return {
                k: None if v in (None, False, "off", "day off", "none") else v
                for k, v in value.items()
            }
        return value

    @model_validator(mode="after")
    def _check(self) -> WorkingHours:
        DayHours(start=self.start, end=self.end)  # validates the default window
        return self

    def for_day(self, day: Weekday) -> tuple[time, time] | None:
        """Return the (start, end) for a weekday, or None for a day off."""
        if day in self.weekdays:
            hours = self.weekdays[day]
            return hours.window if hours is not None else None
        return DayHours(start=self.start, end=self.end).window


class PlanSettings(_Strict):
    """Every default of the weekly plan; each field is optional (these are the defaults)."""

    apply_minutes: int = Field(default=90, ge=10, le=480)
    outreach_minutes: int = Field(default=30, ge=5, le=240)
    #: The most one day may take of the weekly time budget (0.5 is half).
    daily_share: float = Field(default=0.5, gt=0, le=1)
    #: Free gaps shorter than this many minutes are not used.
    min_gap_minutes: int = Field(default=30, ge=5, le=240)
    tasks_per_plan: int = Field(default=5, ge=1, le=20)
    working_hours: WorkingHours = Field(default_factory=WorkingHours)


class Preferences(_Strict):
    """The contents of `preferences.yaml`."""

    hard_constraints: HardConstraints = Field(default_factory=HardConstraints)
    timeline: Timeline = Field(default_factory=Timeline)
    #: Hours per week the user can put into the job search (feeds the weekly plan).
    weekly_time_budget_hours: float = Field(default=5.0, gt=0, le=80)
    #: How the weekly plan is built; every field is optional.
    plan: PlanSettings = Field(default_factory=PlanSettings)
    #: Fields of study the user counts as their own, beyond their degree (for example a physics
    #: major listing "electrical engineering"). Degree field is never a filter; it helps scoring.
    also_qualified_fields: list[str] = Field(default_factory=list)
    #: Points (on a 0 to 10 scale) an internship ranks below a full-time job. Ordering only; the
    #: stored score is never changed. 0 means no penalty.
    internship_rank_penalty: float = Field(default=0.0, ge=0, le=10)
    #: Your work authorization, if you want citizenship-required jobs checked. Unset: they are
    #: only marked uncertain.
    work_authorization: Literal["us_citizen", "work_authorized", "needs_sponsorship"] | None = None
    #: Countries (two-letter codes such as "US") where you can already work. A job in any other
    #: country gets a work-visa flag; unset, every country does (CH-122). Keep this file private.
    work_rights: list[str] = Field(default_factory=list)
    #: Other names for a school, by its canonical name: {"Tufts University": ["Jumbo U"]}.
    school_aliases: dict[str, list[str]] = Field(default_factory=dict)
    #: Your own names for companies that Career Hub counts as one: {"Old Name": "Name Now"}.
    company_aliases: dict[str, str] = Field(default_factory=dict)

    @field_validator("work_rights")
    @classmethod
    def _check_work_rights(cls, value: list[str]) -> list[str]:
        """Accept two-letter country codes only, stored in capitals."""
        codes = [item.strip().upper() for item in value]
        # UK is written GB, and a right to work in the EU holds in each of its countries (CH-330).
        meant = {"UK": ("GB",), "EU": EU_COUNTRIES}
        codes = list(dict.fromkeys(c for code in codes for c in meant.get(code, (code,))))
        bad = [c for c in codes if not (len(c) == 2 and c.isalpha())]
        if bad:
            raise ValueError("work_rights takes two-letter country codes such as US, CA, DE")
        return codes

    @field_validator("company_aliases")
    @classmethod
    def _check_aliases(cls, value: dict[str, str]) -> dict[str, str]:
        """Reject blank names and loops now, with a clear message, not at import time."""
        resolve_aliases(value)
        return value

    def alias_keys(self) -> dict[str, str]:
        """Return the aliases as company keys, ready for `company_key(name, aliases)`."""
        return resolve_aliases(self.company_aliases)
