"""Closed jobs leave Today and the Plan, and one job shows once (CH-261). Made-up data."""

from __future__ import annotations

import pytest
import test_same_job
from sqlalchemy import select
from test_same_job import ENGINEER, Boards

from careerhub.core.models import Assessment, Job, Source
from careerhub.modules.jobs.applications import track
from careerhub.modules.jobs.manual import add_job, set_manual_job_closed
from careerhub.modules.jobs.reactions import react
from careerhub.modules.jobs.sources import approve_source, disable_source
from careerhub.modules.jobs.store import NormalizedJob, only_visible_copies, store_jobs

boards = test_same_job.boards  # a company board and a search site, night by night
LINK = "https://www.linkedin.com/jobs/view/1"


def add_by_hand(boards: Boards, title: str = "Engineer") -> Job:
    """Add a job from pasted text; it has no location, unlike the board's posting."""
    job = add_job(boards.session, LINK, "Acme", title, "Pasted text").job
    boards.session.add(Assessment(job_id=job.id, filter_passed=True, fit_score=80, explanation="x"))
    boards.session.commit()
    return job


def test_a_job_added_by_link_closes_with_the_companys_own_posting(boards: Boards) -> None:
    by_hand = add_by_hand(boards)
    boards.night([ENGINEER], [("m1", "Engineer")])
    boards.session.query(Assessment).filter(Assessment.job_id != by_hand.id).delete()
    boards.session.commit()
    assert boards.shown()[:2] == (1, 1)  # one job, shown before the board's posting has a score
    boards.night([])
    assert by_hand.status == "closed"
    boards.night([ENGINEER], [("m1", "Engineer")])
    assert boards.shown()[:2] == (1, 1)  # it is back, once
    boards.night([])
    # The user can still say otherwise, and the next night leaves that alone.
    set_manual_job_closed(boards.session, by_hand.id, False)
    boards.night([])
    assert boards.shown()[:2] == (1, 1)


def test_pasted_text_is_not_tied_to_one_of_two_openings(boards: Boards) -> None:
    """It has no location, so it could be the posting in the other city."""
    by_hand = add_by_hand(boards)
    react(boards.session, by_hand.id, "applied")
    boards.night([ENGINEER, ("a2", "Engineer")])
    assert boards.shown()[:2] == (2, 2)
    boards.night([("a2", "Engineer")])
    assert by_hand.status == "new"


def test_a_link_to_a_stopped_sources_job_can_be_added(boards: Boards) -> None:
    boards.night([("7", "Engineer")])
    disable_source(boards.session, boards.board.id)
    boards.session.commit()
    job = add_job(boards.session, "https://e.x/7", "Acme", "Engineer", "Pasted").job
    visible = boards.session.scalars(only_visible_copies(select(Job))).all()
    assert visible == [job]


def test_a_reaction_to_the_job_added_by_link_holds_once_the_board_lists_it(
    boards: Boards,
) -> None:
    react(boards.session, add_by_hand(boards).id, "applied")
    boards.night([ENGINEER], [("m1", "Engineer")])
    assert boards.shown() == (0, 0, 0)


def test_only_the_same_role_is_tied_together(boards: Boards) -> None:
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


def test_a_second_opening_shows_when_a_search_site_lists_the_first(boards: Boards) -> None:
    boards.night([ENGINEER], [("m1", "Engineer")])
    boards.night([ENGINEER, ("a2", "Engineer")], [("m1", "Engineer")])
    assert boards.shown()[:2] == (2, 2)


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


def test_links_lead_to_the_original_so_a_third_source_adds_no_second_card(boards: Boards) -> None:
    boards.night([ENGINEER], [("m1", "Engineer")])
    boards.night([("a9", "Engineer")], [("m1", "Engineer")])  # reposted the same night
    third = Source(kind="lever", name="Other", url="o", status="approved")
    boards.session.add(third)
    boards.session.commit()
    store_jobs(
        boards.session, third, [NormalizedJob("Acme", "g1", "Engineer", "https://e.x/g", "Boston")]
    )
    jobs = {job.external_id: job for job in boards.session.scalars(select(Job))}
    assert {job.duplicate_of_id for job in jobs.values()} == {None, jobs["a1"].id}
    for gone in ("m1", "a9"):
        jobs[gone].status = "closed"
        boards.session.commit()
        visible = only_visible_copies(select(Job).where(Job.status != "closed"))
        assert len(boards.session.scalars(visible).all()) == 1


def visible(boards: Boards) -> set[str]:
    query = only_visible_copies(select(Job).where(Job.status != "closed"))
    return {job.external_id for job in boards.session.scalars(query)}


def test_a_second_opening_shows_after_a_repost(boards: Boards) -> None:
    boards.night([ENGINEER], [("m1", "Engineer")])
    boards.night([("a9", "Engineer")], [("m1", "Engineer")])
    boards.night([("a9", "Engineer"), ("a2", "Engineer")], [("m1", "Engineer")])
    assert visible(boards) == {"m1", "a2"}  # one for each opening


def test_a_cut_off_listing_does_not_hide_a_second_opening(boards: Boards) -> None:
    """The first posting was missing only because the listing was cut short."""
    boards.night([ENGINEER], [("m1", "Engineer")])
    boards.night([("a2", "Engineer")], [("m1", "Engineer")], cut_off=True)
    boards.night([ENGINEER, ("a2", "Engineer")], [("m1", "Engineer")])
    assert visible(boards) == {"a1", "a2"}


def test_two_openings_pair_up_with_two_on_the_search_site(boards: Boards) -> None:
    """The second one was left apart, so a job that was turned down came back."""
    boards.night([], [("m1", "Engineer"), ("m2", "Engineer")])
    react(boards.session, 2, "not_interested")
    boards.night([ENGINEER, ("a2", "Engineer")], [("m1", "Engineer"), ("m2", "Engineer")])
    assert visible(boards) == {"m1", "m2"} and boards.shown() == (1, 1, 1)


def test_a_posting_that_comes_back_does_not_hide_the_one_that_replaced_it(boards: Boards) -> None:
    boards.night([ENGINEER], [("m1", "Engineer")])
    boards.night([("a2", "Engineer")], [("m1", "Engineer")])
    boards.night([ENGINEER, ("a2", "Engineer")], [("m1", "Engineer")])
    assert visible(boards) == {"a1", "a2"}
