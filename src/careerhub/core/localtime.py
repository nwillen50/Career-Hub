"""The user's calendar day. Times are stored in UTC; days are counted where the user is."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from careerhub.core.settings import load_settings


def local_time(moment: datetime) -> datetime:
    """Return `moment` in the user's timezone (the `timezone` setting)."""
    return moment.astimezone(ZoneInfo(load_settings().timezone))


def user_day(moment: datetime) -> date:
    """Return the day `moment` falls on in the user's timezone (the `timezone` setting).

    In the evening in New York the UTC date is already tomorrow's, so `moment.date()` is wrong for
    anything the user sees.
    """
    return local_time(moment).date()
