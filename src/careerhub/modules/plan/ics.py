"""Reads busy time from a calendar file (`.ics`) the user exports or subscribes to.

Google Calendar and Outlook can both produce an iCalendar file or private feed, which needs no
sign-in and no app registration (live sync waits for CH-30). Only *when* is read: event titles,
descriptions, places, and attendees are never touched, and not kept. Rules:

- Repeating events are expanded.
- Events marked "free" (`TRANSP:TRANSPARENT`), cancelled events, and tentative-free all-day items
  such as holidays do not count as busy.
- All-day events that are marked busy block the whole local day.
- Times with no timezone are read in the user's timezone.
- An entry that can't be read is left out, and `unread` says so; the others still count (CH-326).
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from math import prod
from pathlib import Path
from typing import Any

import icalendar
import recurring_ical_events

from careerhub.modules.plan.freebusy import Interval, merge

#: No time zone is further than this from UTC, so asking for this much more on each side finds every
#: all-day or zone-less event of the user's own days.
_ANY_ZONE = timedelta(days=1)
#: A longer event is a placeholder, not time the user is busy.
_LONGEST = timedelta(days=5 * 366)


#: What the libraries raise for an entry they can't read.
_UNREADABLE = (KeyError, ValueError, TypeError, AttributeError, OverflowError)
#: Parts that say nothing about when the user is busy: to-dos, notes, and an event's alarms.
_NOT_BUSY = frozenset(("VTODO", "VJOURNAL", "VALARM", "VFREEBUSY"))
#: A repeat rule with more times a day than this is not a real one.
_MOST_TIMES_A_DAY = 100


class IcsError(Exception):
    """The calendar file can't be read. The message never includes its contents."""


class IcsCalendar:
    """A `FreeBusySource` backed by iCalendar text."""

    def __init__(self, text: str | bytes, zone: tzinfo) -> None:
        """Parse `text`; naive times are interpreted in `zone`. Raises `IcsError` if unreadable."""
        #: After `busy`: True when an event could not be read, so the user may be busy then.
        self.unread = False
        try:
            decoded = text.decode("utf-8-sig") if isinstance(text, bytes) else text
            around, blocks = _blocks(decoded)
            try:
                self._calendar = _parse(around, blocks)
            except _UNREADABLE:  # find the ones at fault
                kept = [block for block in blocks if _is_readable(block)]
                if not any(_is_event(block) for block in kept):
                    raise
                self.unread = sum(map(_is_event, kept)) < sum(map(_is_event, blocks))
                self._calendar = _parse(around, kept)
        except _UNREADABLE:
            raise IcsError("The calendar file is not valid iCalendar data.") from None
        self._zone = zone
        zones = {str(part.get("TZID")) for part in self._calendar.walk("VTIMEZONE")}
        self._lost_zones = {name for block in blocks if (name := _zone_name(block))} - zones
        # One event without a usable start must not make the whole calendar unreadable.
        self._doubtful = [
            event
            for event in self._calendar.walk("VEVENT")
            if _is_busy(event)
            and (not _has_usable_start(event) or self._zone_is_lost(event) or _lost_parts(event))
        ]
        self._calendar.subcomponents = [
            part
            for part in self._calendar.subcomponents
            if part.name != "VEVENT" or (_has_usable_start(part) and not _never_ends(part))
        ]
        self._doubtful += _tell_apart(self._calendar.walk("VEVENT"))
        for part in self._calendar.walk("VEVENT"):
            if "RRULE" in part and not _repeats_sensibly(part):
                del part["RRULE"]  # counted once: expanding it could take forever
                self.unread = self.unread or _is_busy(part)
            elif "RRULE" in part:
                _end_like_the_start(part, zone)

    @classmethod
    def from_file(cls, path: Path, zone: tzinfo) -> IcsCalendar:
        """Read a calendar file from disk."""
        try:
            return cls(path.read_bytes(), zone)
        except OSError:
            raise IcsError(f"Can't read {path.name}.") from None

    def busy(self, start: datetime, end: datetime) -> list[Interval]:
        """Return merged busy intervals overlapping [start, end), clipped to it."""
        # The library compares all-day and zone-less events with `start` as if they were UTC, so
        # it would drop today's in the evening (CH-268). Extra ones are clipped below.
        found: list[Interval] = []
        self.unread = self.unread or any(_may_touch(e, start, end) for e in self._doubtful)
        for event in self._expand(start - _ANY_ZONE, end + _ANY_ZONE):
            if not _is_busy(event):
                continue
            try:
                span = self._span(event.start, event.end)
            except _UNREADABLE:
                self.unread = True
                continue  # one malformed event must not hide the rest of the calendar
            low, high = max(span.start, start), min(span.end, end)
            if high > low:  # the library can return events that only touch the range
                found.append(Interval(low, high))
        return merge(found)

    def _zone_is_lost(self, event: Any) -> bool:
        """Say whether an event's time zone is described in the file but can't be read."""
        try:
            return str(event["DTSTART"].params.get("TZID")) in self._lost_zones
        except (KeyError, AttributeError):
            return False

    def _expand(self, start: datetime, end: datetime) -> list[Any]:
        """Return every event in the range, each repeat on its own, without the unreadable ones."""
        try:
            return list(recurring_ical_events.of(self._calendar).between(start, end))
        except _UNREADABLE:
            self.unread = True
        # One is at fault. A series and its changed dates share a UID, so they stay together.
        series: dict[str, list[Any]] = {}
        for event in self._calendar.walk("VEVENT"):
            series.setdefault(str(event.get("UID", id(event))), []).append(event)
        found: list[Any] = []
        for events in series.values():
            one = icalendar.Calendar()
            one.subcomponents = events
            try:
                found += recurring_ical_events.of(one).between(start, end)
            except _UNREADABLE:
                continue
        return found

    def _span(self, begin: date | datetime, finish: date | datetime) -> Interval:
        """Convert an event's start and end (dates or datetimes) to a UTC interval."""
        if not isinstance(begin, datetime) and not isinstance(finish, datetime) and begin == finish:
            finish = begin + timedelta(days=1)  # some files give a day's own date as its end
        return Interval(self._utc(begin), self._utc(finish))

    def _utc(self, value: date | datetime) -> datetime:
        if isinstance(value, datetime):
            return (
                value.astimezone(UTC)
                if value.tzinfo
                else value.replace(tzinfo=self._zone).astimezone(UTC)
            )
        return datetime.combine(value, time(0, 0), self._zone).astimezone(UTC)


def _blocks(text: str) -> tuple[list[str], list[str]]:
    """Split a calendar into its own lines and its entries, without the `_NOT_BUSY` parts."""
    around: list[str] = []
    blocks: list[list[str]] = []
    inside: list[str] = []  # the parts we are in, below the calendar itself
    # A long line goes on in the next one, after a space. `splitlines` also cuts at marks inside
    # an event's text, and what follows them would be read as a line of its own.
    # Empty lines go first: one pattern for both takes minutes on a long run of them (CH-365).
    whole = re.sub(r"\r?\n[ \t]", "", re.sub(r"(?:\r?\n){2,}", "\n", text))
    for line in re.split(r"\r?\n", whole):
        word, _, name = line.rstrip().upper().partition(":")
        if word == "BEGIN" and name != "VCALENDAR":
            if not inside:
                blocks.append([])
            inside.append(name)
        if not inside:
            around.append(line)
        elif not _NOT_BUSY & set(inside):
            blocks[-1].append(line)
        if word == "END" and inside:
            inside.pop()
    return around, ["\r\n".join(block) for block in blocks if block]


def _zone_name(block: str) -> str | None:
    """Return the name of the time zone an entry describes, or None if it describes none."""
    if not block.upper().startswith("BEGIN:VTIMEZONE"):
        return None
    found = re.search(r"^TZID[^:\r\n]*:([^\r\n]+)", block, re.MULTILINE | re.IGNORECASE)
    return found[1].strip() if found else None


def _is_busy(event: Any) -> bool:
    """Say whether an event takes the user's time: not one marked free, or cancelled."""
    free = str(event.get("TRANSP", "OPAQUE")).upper() == "TRANSPARENT"
    return not free and str(event.get("STATUS", "")).upper() != "CANCELLED"


def _is_event(block: str) -> bool:
    return block.strip().upper().startswith("BEGIN:VEVENT")


def _parse(around: list[str], blocks: list[str]) -> Any:
    """Read a calendar from the parts `_blocks` gave: the entries go before its last line."""
    last = max((i for i, line in enumerate(around) if line.strip()), default=0)
    lines = [*around[:last], *blocks, *around[last:]]
    return icalendar.Calendar.from_ical("\r\n".join(lines) + "\r\n")


def _is_readable(block: str) -> bool:
    try:
        _parse(["BEGIN:VCALENDAR", "END:VCALENDAR"], [block])
    except _UNREADABLE:
        return False
    return True


def _may_touch(event: Any, start: datetime, end: datetime) -> bool:
    """Say whether an event that can't be read may fall in the range. One from 2020 doesn't."""
    try:
        begins = event["DTSTART"].dt
        day = date(begins.year, begins.month, begins.day)
    except (KeyError, AttributeError):
        return True
    recent = start.date() - timedelta(days=31)
    repeats = "RRULE" in event or bool(_lost_parts(event) & {"RRULE", "RDATE"})
    return (repeats or day >= recent) and day <= end.date() + _ANY_ZONE


#: What says how long an event lasts and when it comes back.
_WHEN = frozenset(("DTEND", "DURATION", "RRULE", "RDATE"))


def _lost_parts(event: Any) -> set[str]:
    """Return which of `_WHEN` an event has in the file, but the library couldn't read (CH-351).

    It leaves such a part out and only notes it. "Until midnight" written as 24:00 then has no
    length, and a class with an odd last day is held once.
    """
    lost = {str(name).upper() for name, _ in getattr(event, "errors", [])} & _WHEN
    if "DTEND" in event or "DURATION" in event:  # the other of the two says how long it lasts
        lost -= {"DTEND", "DURATION"}
    return lost


def _tell_apart(events: list[Any]) -> list[Any]:
    """Give events that wrongly share a UID one of their own, or only one would count (CH-351).

    Some timetables use one UID for every class of a course. A changed date of a series
    (RECURRENCE-ID) shares it rightly, and goes with the series that has that day and time.
    A newer version of an event (SEQUENCE) also shares it. Whether it replaces the older one or is
    another class can't be told, so the older ones at other times are returned, as doubtful.
    """
    series: dict[str, list[Any]] = {}
    changes: dict[str, list[Any]] = {}
    for event in events:
        if "UID" in event:
            kind = changes if "RECURRENCE-ID" in event else series
            kind.setdefault(str(event["UID"]), []).append(event)
    doubtful = []
    for uid, same in series.items():
        apart: list[Any] = []  # one for each start
        newest = max(_version(event) for event in same)
        for event in same:
            if event["DTSTART"].dt in [other["DTSTART"].dt for other in apart]:
                continue
            if _version(event) < newest:
                doubtful.append(event)
                continue
            if apart:
                event["UID"] = icalendar.vText(f"{uid}#{len(apart)}")
            apart.append(event)
        for change in changes.get(uid, []) if len(apart) > 1 else []:
            for event in apart:
                if _slot(change["RECURRENCE-ID"].dt) == _slot(event["DTSTART"].dt):
                    change["UID"] = event["UID"]
                    break
    return [event for event in doubtful if _is_busy(event)]


def _version(event: Any) -> int:
    try:
        return int(event.get("SEQUENCE", 0))
    except (TypeError, ValueError):
        return 0


def _slot(moment: date | datetime) -> tuple[int, time | None]:
    """Return the weekday and, for a time, the time of day in its own zone."""
    return moment.weekday(), moment.time() if isinstance(moment, datetime) else None


def _has_usable_start(event: icalendar.Event) -> bool:
    """Say whether an event has a start time we can read."""
    try:
        return "DTSTART" in event and event.start is not None
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def _never_ends(event: icalendar.Event) -> bool:
    """Say whether an event lasts for years, such as one that ends on 9999-12-31.

    It says nothing about when the user is free, and the library can't look that far.
    """
    try:
        return bool(event.end - event.start > _LONGEST)
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return False


def _end_like_the_start(event: icalendar.cal.Component, zone: tzinfo) -> None:
    """Read a repeat rule's end as the event's own time is written (CH-322).

    The standard asks for that, but some timetables end a timed event on a plain date, or without
    its time zone. The last class would then be left out, and planned over.
    """
    try:
        start = event["DTSTART"].dt
        rules = event["RRULE"]
        if not isinstance(start, datetime):
            return
        for rule in rules if isinstance(rules, list) else [rules]:
            fixed: list[Any] = []
            for until in _values(rule, "UNTIL"):
                if not isinstance(until, datetime):  # through the end of that day
                    until = datetime.combine(until, time(23, 59, 59))
                    own_zone = zone if start.tzname() == "UTC" else start.tzinfo
                elif until.tzinfo is None:
                    own_zone = start.tzinfo
                else:
                    fixed.append(until)
                    continue
                if start.tzinfo is not None:
                    until = until.replace(tzinfo=own_zone).astimezone(UTC)
                fixed.append(until)
            if fixed:
                rule["UNTIL"] = fixed
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return  # left as it is; `busy` copes with what can't be read


def _repeats_sensibly(event: icalendar.cal.Component) -> bool:
    """Say whether an event's repeat rule can be expanded quickly.

    A rule that repeats every 0 weeks never ends, and one that repeats every second or minute has
    millions of dates. No calendar app writes these.
    """
    rules = event["RRULE"]
    for rule in rules if isinstance(rules, list) else [rules]:
        if any(int(step) < 1 for step in _values(rule, "INTERVAL")):
            return False
        if any(str(f).upper() in ("SECONDLY", "MINUTELY") for f in _values(rule, "FREQ")):
            return False
        times = [max(1, len(_values(rule, f"BY{unit}"))) for unit in ("HOUR", "MINUTE", "SECOND")]
        if not _values(rule, "BYHOUR") and "HOURLY" in map(str.upper, _values(rule, "FREQ")):
            times[0] = 24
        if prod(times) > _MOST_TIMES_A_DAY:
            return False
    return True


def _values(rule: icalendar.vRecur, name: str) -> list[Any]:
    """Return a repeat rule's values for `name` as a list (the parser keeps lists)."""
    found = rule.get(name, [])
    return list(found) if isinstance(found, list | tuple) else [found]
