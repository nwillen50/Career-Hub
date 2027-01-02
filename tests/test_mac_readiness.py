"""Code that only runs on a Mac, checked with doubles before the first Mac session (CH-339)."""

from __future__ import annotations

import sys
import types
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from careerhub import menubar
from careerhub.menubar import WebLauncher
from careerhub.modules.plan.apple import AppleCalendar, RawEvent


def test_open_today_message_is_shown_without_an_app_bundle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """rumps.notification raises for a Python with no Info.plist, as uv's has none.

    rumps prints an exception from a menu callback and goes on, so the click does nothing visible.
    """
    seen: list[str] = []
    callbacks: list[Any] = []

    def notification(*args: Any, **kwargs: Any) -> None:  # what rumps 0.4.0 does there
        raise RuntimeError("Failed to setup the notification center.")

    class App:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.title = ""

        def run(self) -> None:
            callbacks[0](None)  # the user picks "Open Today"

    rumps = types.SimpleNamespace(
        App=App,
        MenuItem=lambda title, callback: callbacks.append(callback),
        Timer=lambda *a: types.SimpleNamespace(start=lambda: None),
        events=types.SimpleNamespace(before_quit=types.SimpleNamespace(register=lambda f: None)),
        notification=notification,
        alert=lambda *a, **k: seen.append("alert"),
    )
    monkeypatch.setitem(sys.modules, "rumps", rumps)
    monkeypatch.setattr(menubar.sys, "platform", "darwin")
    monkeypatch.setattr(menubar, "read_state", lambda: menubar.UNKNOWN)
    monkeypatch.setattr(WebLauncher, "open_today", lambda self: "Career Hub is already running")
    monkeypatch.setattr(  # MacNotifier's osascript, the other way to show it
        "careerhub.modules.notify.subprocess.run",
        lambda *a, **k: seen.append("osascript") or types.SimpleNamespace(returncode=0),
    )
    try:
        menubar.run_icon()
    except RuntimeError:
        pass  # rumps's own menu callback catches this and prints a traceback
    assert seen, "the message was never shown"


def test_an_all_day_event_in_a_calendar_without_availability_leaves_the_day_free() -> None:
    """EKEventAvailabilityNotSupported is -1: the calendar has no free or busy setting."""
    day = datetime(2026, 10, 21, 4, tzinfo=UTC)

    class Store:
        def calendar_names(self) -> list[str]:
            return ["Birthdays"]

        def events(self, *args: Any) -> list[RawEvent]:
            return [RawEvent(day, day + timedelta(days=1), all_day=True, availability=-1)]

    assert AppleCalendar(Store()).busy(day, day + timedelta(days=7)) == []


def test_a_server_that_was_too_slow_is_stopped_so_the_next_click_works() -> None:
    """Left running, it holds the port and its link is lost until the icon is quit."""
    stopped: list[bool] = []
    process = types.SimpleNamespace(
        stdout=None, terminate=lambda: stopped.append(True), wait=lambda timeout: 0
    )
    launcher = WebLauncher(
        8765, lambda *a, **k: process, lambda url: True, lambda port: False, lambda: 1
    )
    assert "could not start" in launcher.open_today()
    assert stopped


@pytest.mark.parametrize(("all_day", "availability"), [(True, 0), (False, -1)])
def test_a_busy_day_off_and_a_timed_event_still_block(all_day: bool, availability: int) -> None:
    day = datetime(2026, 10, 21, 4, tzinfo=UTC)

    class Store:
        def calendar_names(self) -> list[str]:
            return ["Work"]

        def events(self, *args: Any) -> list[RawEvent]:
            return [RawEvent(day, day + timedelta(hours=9), all_day, availability)]

    assert len(AppleCalendar(Store()).busy(day, day + timedelta(days=7))) == 1
