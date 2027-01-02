"""Two openings with one title in the plan, one deadline line, search, and schools (CH-379)."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session
from test_plan_results import NOW, NY, add_job, session  # noqa: F401 (the fixture)

from careerhub.core.models import Assessment, Job, Source
from careerhub.core.settings import Settings
from careerhub.modules.attention import AttentionState
from careerhub.modules.jobs.applications import track, tracker_rows
from careerhub.modules.network.schools import same_school
from careerhub.modules.plan.suggest import suggest_week
from careerhub.web.today import gather_today


def two_openings(db: Session, deadline: str | None = None) -> tuple[Job, Job]:
    """One board, one title and place, two postings: the user wants only the second."""
    first, second = add_job(db, 1, 80), add_job(db, 2, 80, deadline=deadline)
    second.title, second.dedupe_key = first.title, first.dedupe_key
    db.commit()
    track(db, second.id, "interested", now=NOW)
    return first, second


def test_the_opening_you_chose_is_planned_and_not_its_twin(session: Session) -> None:  # noqa: F811
    _, second = two_openings(session)
    plan = suggest_week(session, Settings(timezone="America/New_York"), 1.5, NOW)
    assert [block.task.job_id for block in plan.blocks] == [second.id]


def test_the_twin_takes_no_place_from_another_chosen_job(session: Session) -> None:  # noqa: F811
    _, second = two_openings(session)
    other = add_job(session, 3, 60, "Beta")
    track(session, other.id, "interested", now=NOW)
    plan = suggest_week(session, Settings(timezone="America/New_York"), 3, NOW)
    assert {block.task.job_id for block in plan.blocks} == {second.id, other.id}


def test_a_chosen_opening_without_a_score_is_planned_by_its_deadline(
    session: Session,  # noqa: F811
) -> None:
    _, second = two_openings(session, "2026-10-26")
    session.query(Assessment).filter_by(job_id=second.id).one().fit_score = None
    session.commit()
    plan = suggest_week(session, Settings(timezone="America/New_York"), 5, NOW)
    assert second.id in {block.task.job_id for block in plan.blocks}


def test_one_job_tracked_at_two_sources_is_one_deadline(session: Session) -> None:  # noqa: F811
    session.add(Source(kind="lever", name="l", url="l", status="approved"))
    first, copy = (add_job(session, n, 80, deadline="2026-10-24") for n in (1, 2))
    copy.source_id, copy.dedupe_key, copy.duplicate_of_id = 2, first.dedupe_key, first.id
    for row in session.query(Assessment):
        row.fit_score = None
    session.commit()
    for job in (first, copy):
        track(session, job.id, "interested", now=NOW)
    assert len(gather_today(session, NOW).deadlines) == 1


def test_the_tracker_finds_a_name_typed_without_its_accent(session: Session) -> None:  # noqa: F811
    track(session, add_job(session, 1, 80, "Café Soleil").id, "interested", now=NOW)
    assert len(tracker_rows(session, text="cafe")) == 1


@pytest.mark.parametrize("place", ["York", "Lincoln"])
def test_x_university_is_not_the_university_of_x(place: str) -> None:
    assert same_school([f"University of {place}"], [f"{place} University"]) is None


def test_the_icon_counts_one_as_one() -> None:
    assert AttentionState(1, 1, False).description == "1 follow-up due, 1 new top job"
    assert AttentionState(0, 2, False).description == "0 follow-ups due, 2 new top jobs"
