"""The one morning notification (CH-147, PRD "Getting the user's attention").

After the nightly run: one notification saying how many top jobs and follow-ups are waiting,
or that the run failed or was skipped. At most one a day, and never a company, title, or person in
its text. Clicking it opens Today. The notification is a local macOS banner on the user's own Mac;
nothing is sent to anyone. (The email-to-self escalation stays off and is not built.)

`Notifier` is the seam: tests use `FakeNotifier`; the Mac uses `MacNotifier`, which asks macOS to
show a banner through `osascript`. Whether a banner can carry a click-through without a signed app
is the CH-33 spike, to be checked on a Mac.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Protocol

from careerhub.core.files import write_private
from careerhub.core.paths import data_dir
from careerhub.modules.attention import AttentionState

STATE_FILENAME = "attention-notified.json"


@dataclass(frozen=True)
class Notification:
    """What to show: a title and a body, and the page that clicking opens."""

    title: str
    body: str
    opens: str = "Today"


class Notifier(Protocol):
    """Something that can show a notification."""

    def send(self, notification: Notification) -> None:
        """Show `notification` to the user."""


@dataclass
class FakeNotifier:
    """A notifier for tests: it records what it was asked to show."""

    sent: list[Notification] = field(default_factory=list)

    def send(self, notification: Notification) -> None:
        """Record `notification` instead of showing it."""
        self.sent.append(notification)


class MacNotifier:
    """Shows a banner through macOS's `osascript`. Only works on a Mac."""

    @staticmethod
    def command(notification: Notification) -> list[str]:
        """Return the command line for `notification` (quotes and backslashes are escaped)."""

        def quote(text: str) -> str:
            return text.replace("\\", "\\\\").replace('"', '\\"')

        script = (
            f'display notification "{quote(notification.body)}" '
            f'with title "{quote(notification.title)}"'
        )
        return ["osascript", "-e", script]

    def send(self, notification: Notification) -> None:
        """Show the banner (raises `RuntimeError` off a Mac)."""
        if sys.platform != "darwin":
            raise RuntimeError("Notifications can only be shown on a Mac.")
        done = subprocess.run(self.command(notification), check=False, timeout=30)
        if done.returncode != 0:  # not shown: the day must not be used up (see notify_once_a_day)
            raise RuntimeError(f"macOS did not show the notification (exit {done.returncode}).")


def message_for(state: AttentionState) -> Notification | None:
    """Return the morning message for `state`, or None when there is nothing to say."""
    if state.error and not state.skipped:
        return Notification(
            "Career Hub", "The nightly run failed. Open Today to see what happened."
        )
    # A skip is newer than any run that failed before it.
    first = "Last night's run was skipped: the Mac was on battery. " if state.skipped else ""
    if state.never_started and not state.skipped:  # nothing was recorded, so nothing else says so
        first = "Last night's run did not start. Run hub nightly now. "
    if state.backup_failed:
        first += "The last backup failed: see System status. "
    if state.count == 0:
        return Notification("Career Hub", first + "Open Today.") if first else None
    parts = []
    if state.new_top_jobs:  # not "new": they stay until you react to them (CH-323)
        many = "s" if state.new_top_jobs != 1 else ""
        parts.append(f"{state.new_top_jobs} top job{many} to look at")
    if state.follow_ups_due:
        parts.append(
            f"{state.follow_ups_due} follow-up{'s' if state.follow_ups_due != 1 else ''} due"
        )
    return Notification("Career Hub", first + " and ".join(parts) + ". Open Today.")


#: What to show when a file the user edited can't be read, so not even the counts are known.
BROKEN_FILE = Notification(
    "Career Hub", "A file you edited has a mistake, so Career Hub can't run. Open Today to see it."
)
#: What to show when the database can't be opened: the run that needs it failed the same way.
CANT_OPEN = Notification(
    "Career Hub",
    "Career Hub can't open its data, so nothing ran last night. Run hub attention in the terminal.",
)
#: How long to wait for tonight's run to appear, then for it to finish (in pauses, not on the clock,
#: because the Mac may sleep in between).
START_PAUSE, START_TRIES = 15.0, 10
FINISH_PAUSE, FINISH_TRIES = 30.0, 720


def wait_for_run(
    started: Callable[[], bool],
    alive: Callable[[], bool],
    sleep: Callable[[float], None],
) -> bool:
    """Wait until tonight's run is over, so the notification is about it (CH-274).

    When the Mac wakes, launchd starts the missed run and the notification at the same moment.
    `started` says whether tonight's run has begun, `alive` whether one is working. Returns False if
    a run was still working after about six hours.
    """
    for _ in range(START_TRIES):
        if started() or alive():
            break
        sleep(START_PAUSE)
    for _ in range(FINISH_TRIES):
        if not alive():
            return True
        sleep(FINISH_PAUSE)
    return False


def _state_path() -> Path:
    return data_dir() / STATE_FILENAME


def last_notified() -> date | None:
    """Return the day the last notification was shown, or None."""
    try:
        return date.fromisoformat(json.loads(_state_path().read_text(encoding="utf-8"))["day"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def notify_once_a_day(
    state: AttentionState | None,
    today: date,
    notifier: Notifier,
    otherwise: Notification = BROKEN_FILE,
) -> Notification | None:
    """Show the morning notification if there is something to say and none was shown today.

    With no `state` (a file the user edited can't be read) it shows `otherwise` instead. Returns
    what was shown, or None. A failed send is not recorded, so the next try can show it.
    """
    if last_notified() == today:
        return None
    notification = message_for(state) if state is not None else otherwise
    if notification is None:
        return None
    notifier.send(notification)
    _state_path().parent.mkdir(parents=True, exist_ok=True)
    write_private(_state_path(), json.dumps({"day": today.isoformat()}) + "\n")
    return notification
