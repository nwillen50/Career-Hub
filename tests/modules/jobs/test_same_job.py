"""A job the user handled stays handled under every posting of it (CH-260). Made-up data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import NormalizedJob, store_jobs
from careerhub.modules.jobs.applications import track
from careerhub.modules.jobs.reactions import react
from careerhub.modules.plan.weekly import build_tasks
from careerhub.web.browse_view import BrowseQuery, gather_browse
from careerhub.web.today import gather_today

NIGHT = datetime(2026, 12, 1, 7, tzinfo=UTC)
ENGINEER = ("a1", "Engineer")


class Boards:
    """Acme's own board (a full listing) and a search site (a partial one)."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.board = Source(kind="greenhouse", name="Acme", url="a", status="approved")
        self.search = Source(kind="themuse", name="The Muse", url="m", status="approved")
        session.add_all([self.board, self.search])
        session.commit()
        self.nights = 0

    def night(
        self,
        board: list[tuple[str, str]],
        search: list[tuple[str, str]] | None = None,
        cut_off: bool = False,
    ) -> None:
        """Store one night's listings and score what is new (`cut_off`: an incomplete board)."""
        now = NIGHT + timedelta(days=self.nights)
        self.nights += 1
        for source, rows in ((self.board, board), (self.search, search or [])):
            jobs = [
                NormalizedJob("Acme", i, title, f"https://e.x/{i}", "Boston") for i, title in rows
            ]
            store_jobs(self.session, source, jobs, now, partial=cut_off or source is self.search)
        scored = set(self.session.scalars(select(Assessment.job_id)))
        deadline = (now + timedelta(days=4)).date().isoformat()  # never over during a test
        for job in self.session.scalars(select(Job)):
            job.structured_fields = {"fields": {"deadline": deadline}}
            if job.id not in scored:
                self.session.add(
                    Assessment(job_id=job.id, filter_passed=True, fit_score=80, explanation="x")
                )
        self.session.commit()

    def shown(self) -> tuple[int, int, int]:
        """Return how many jobs Today shows, the Plan has to apply to, and have a deadline."""
        now = NIGHT + timedelta(days=self.nights)
        today = gather_today(self.session, now)
        tasks = build_tasks(self.session, ZoneInfo("America/New_York"), now=now)
        apply = [task for task in tasks if task.kind == "apply"]
        return len(today.jobs), len(apply), len(today.deadlines)


@pytest.fixture
def boards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Boards:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return Boards(session_factory(engine)())


@pytest.mark.parametrize("reaction", ["applied", "not_interested"])
def test_another_sources_posting_does_not_come_back(boards: Boards, reaction: str) -> None:
    boards.night([ENGINEER], [("m1", "Engineer")])
    assert boards.shown() == (1, 1, 1)
    react(boards.session, 1, reaction)
    assert boards.shown() == (0, 0, 0)
    boards.night([], [("m1", "Engineer")])  # the company closed it; the search still lists it
    assert boards.shown() == (0, 0, 0)
    hidden = gather_browse(boards.session, BrowseQuery(reacted="hide"))
    assert (hidden.total, gather_browse(boards.session, BrowseQuery()).total) == (0, 1)


def test_the_original_does_not_come_back_after_its_copy_was_handled(boards: Boards) -> None:
    boards.night([ENGINEER], [("m1", "Engineer")])
    boards.night([], [("m1", "Engineer")])
    react(boards.session, 2, "applied")  # the copy that stood in for it
    boards.night([ENGINEER], [("m1", "Engineer")])
    assert boards.shown() == (0, 0, 0)


@pytest.mark.parametrize(
    "reaction, shown",
    [("applied", (0, 0, 0)), ("not_interested", (0, 0, 0)), ("interested", (1, 1, 1))],
)
def test_a_repost_is_news_only_for_a_job_the_user_still_wants(
    boards: Boards, reaction: str, shown: tuple[int, int, int]
) -> None:
    boards.night([ENGINEER])
    react(boards.session, 1, reaction)
    boards.night([])
    boards.night([("a2", "Engineer")], [("m2", "Engineer")])  # the repost has a copy too
    boards.night([], [("m2", "Engineer")])
    assert boards.shown() == shown


def test_two_openings_and_other_companies_are_separate_jobs(boards: Boards) -> None:
    boards.night([ENGINEER, ("a2", "Engineer"), ("a3", "Analyst")])
    react(boards.session, 1, "applied")
    assert boards.shown() == (2, 2, 2)


def test_two_openings_stay_two_when_a_search_site_lists_one_of_them(boards: Boards) -> None:
    """The search site's copy matches both, so one reaction hid both."""
    boards.night([ENGINEER, ("a2", "Engineer")], [("m1", "Engineer")])
    react(boards.session, 1, "not_interested")
    assert boards.shown() == (1, 1, 1)
    react(boards.session, 2, "not_interested")
    assert boards.shown() == (0, 0, 0)


def test_a_status_corrected_in_the_tracker_brings_every_posting_back(boards: Boards) -> None:
    boards.night([ENGINEER], [("m1", "Engineer")])
    track(boards.session, 1, "applied")
    boards.night([], [("m1", "Engineer")])
    assert boards.shown()[1] == 0
    track(boards.session, 1, "interested")
    assert boards.shown()[1] == 1
