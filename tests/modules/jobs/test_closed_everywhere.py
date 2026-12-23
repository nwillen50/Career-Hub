"""Closed jobs leave Today and the Plan, and one job shows once (CH-261). Made-up data."""

from __future__ import annotations

import pytest
import test_same_job
from sqlalchemy import select
from test_same_job import ENGINEER, Boards

from careerhub.core.models import Assessment, Job
from careerhub.modules.jobs.applications import track
from careerhub.modules.jobs.manual import add_job, set_manual_job_closed
from careerhub.modules.jobs.reactions import react
from careerhub.modules.jobs.sources import approve_source, disable_source

boards = test_same_job.boards  # a company board and a search site, night by night
LINK = "https://www.linkedin.com/jobs/view/1"


def add_by_hand(boards: Boards, title: str = "Engineer") -> Job:
    """Add a job from pasted text; it has no location, unlike the board's posting."""
    job = add_job(boards.session, LINK, "Acme", title, "Pasted text").job
    boards.session.add(Assessment(job_id=job.id, filter_passed=True, fit_score=80, explanation="x"))
    boards.session.commit()
    return job


def test_the_company_board_takes_over_a_job_added_by_link(boards: Boards) -> None:
    by_hand = add_by_hand(boards)
    assert boards.shown()[:2] == (1, 1)
    boards.night([ENGINEER])
    assert boards.shown()[:2] == (1, 1)  # one job, not two
    boards.night([])
    assert (by_hand.status, boards.shown()[:2]) == ("closed", (0, 0))
    # The user can still say otherwise, and the next night leaves that alone.
    set_manual_job_closed(boards.session, by_hand.id, False)
    boards.night([])
    assert boards.shown()[:2] == (1, 1)


def test_a_reaction_to_the_job_added_by_link_holds_after_the_board_takes_over(
    boards: Boards,
) -> None:
    react(boards.session, add_by_hand(boards).id, "applied")
    boards.night([ENGINEER], [("m1", "Engineer")])
    assert boards.shown() == (0, 0, 0)


def test_only_the_same_role_is_taken_over(boards: Boards) -> None:
    by_hand = add_by_hand(boards, "Analyst")
    boards.night([ENGINEER, ("a2", "Engineer II")])
    boards.night([])
    assert by_hand.status == "new" and by_hand.duplicate_of_id is None


def test_a_stopped_sources_jobs_are_hidden_until_it_is_approved_again(boards: Boards) -> None:
    boards.night([ENGINEER, ("a2", "Analyst"), ("a3", "Chemist")], [("m1", "Analyst")])
    assert boards.shown()[:2] == (3, 3)
    track(boards.session, 1, "interested")  # in the Tracker, so it stays in the Plan
    disable_source(boards.session, boards.board.id)
    boards.session.commit()
    # The Muse's posting stands in for the Analyst; nothing checks on the Chemist any more.
    assert boards.shown()[:2] == (1, 2)
    approve_source(boards.session, boards.board.id)
    boards.session.commit()
    assert boards.shown()[:2] == (2, 3)


@pytest.mark.parametrize("nights", [1, 3])
def test_a_repost_that_a_search_site_also_lists_shows_once(boards: Boards, nights: int) -> None:
    boards.night([ENGINEER], [("m1", "Engineer")])
    boards.night([], [("m1", "Engineer")])
    for _ in range(nights):
        boards.night([("a9", "Engineer")], [("m1", "Engineer")])
        assert boards.shown()[:2] == (1, 1)
    # When the search site drops it, the company's posting is the one shown.
    muse = boards.session.scalars(select(Job).where(Job.external_id == "m1")).one()
    muse.status = "closed"
    boards.session.commit()
    assert boards.shown()[:2] == (1, 1)
