"""What needs the user's attention: the menu-bar count and error state (CH-146).

The count is follow-ups due plus top jobs not yet reacted to (PRD, "Getting the user's attention").
It is the same number Today shows, so the icon never disagrees with the page. The state is plain
data; the real menu-bar helper runs on the user's Mac and reads it (`hub attention --json`). It
holds counts and a yes/no only: no company, title, or person ever appears in it.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from careerhub.catchup import missed_night
from careerhub.core.models import utcnow
from careerhub.core.runlog import ended_runs, why_it_failed
from careerhub.core.settings import load_settings
from careerhub.web.today import gather_today

#: The only menu item (runs are scheduled; opening Today is the daily action).
MENU_ITEMS = ("Open Today",)


@dataclass(frozen=True)
class AttentionState:
    """The counts behind the menu-bar icon."""

    follow_ups_due: int
    new_top_jobs: int
    #: True when the latest nightly run failed (the icon shows a red dot).
    error: bool
    #: True when the last night was skipped on battery and nothing has run since (CH-323).
    skipped: bool = False
    #: True when the latest nightly run could not make its backup (CH-356).
    backup_failed: bool = False
    #: True when last night's run didn't even begin. Only the morning notification looks for it.
    never_started: bool = False

    @property
    def count(self) -> int:
        """The number on the icon."""
        return self.follow_ups_due + self.new_top_jobs

    @property
    def label(self) -> str:
        """The icon's text: the count, or "!" with it when the last run failed."""
        return f"! {self.count}" if self.error else str(self.count)

    @property
    def description(self) -> str:
        """The icon's tooltip, in words (so the red dot is never colour alone)."""
        due, new = self.follow_ups_due, self.new_top_jobs
        parts = [
            f"{due} follow-up{'' if due == 1 else 's'} due",
            f"{new} new top job{'' if new == 1 else 's'}",
        ]
        if self.skipped:  # newer than any run, so also than one that failed
            parts.append("last night's run was skipped on battery")
        elif self.error:
            parts.append("the last nightly run failed")
        if self.backup_failed:
            parts.append("the last backup failed")
        return ", ".join(parts)

    def as_json(self) -> dict[str, object]:
        """Return the state for the helper: counts, flag, label, tooltip, and menu."""
        in_words = ("skipped", "backup_failed", "never_started")
        return {
            **{name: value for name, value in asdict(self).items() if name not in in_words},
            "count": self.count,
            "label": self.label,
            "description": self.description,
            "menu": list(MENU_ITEMS),
        }


def attention_state(session: Session, now: datetime | None = None) -> AttentionState:
    """Work out the icon's count and error state as of `now` (reads only; changes nothing)."""
    now = now or utcnow()
    today = gather_today(session, now)
    ended = ended_runs(session, ["nightly"], now)
    return AttentionState(
        follow_ups_due=len(today.follow_ups) + today.more_overdue,
        new_top_jobs=len(today.jobs),
        error=bool(ended) and why_it_failed(ended[0]) is not None,
        skipped=missed_night(session, now, load_settings()) is not None,
        backup_failed=bool(ended) and any("backup failed" in p for p in ended[0].problems or []),
    )
