"""Interests suggested by reactions, used only once confirmed (CH-249, ADR-0052)."""

from __future__ import annotations

from datetime import timedelta

import pytest
import test_explore
from sqlalchemy.orm import Session
from test_explore import add

from careerhub.core.models import Feedback, InterestAnswer, utcnow
from careerhub.modules.jobs.interests import (
    answer,
    confirmed_interests,
    split_topics,
    suggestions,
    with_confirmed,
)
from careerhub.modules.jobs.reactions import react
from careerhub.profile.models import ProfileDoc

session = test_explore.session  # the same empty database


def like(session: Session, focus: str, count: int = 1, reaction: str = "interested") -> None:
    for _ in range(count):
        n = session.query(Feedback).count()
        react(session, add(session, f"{focus} {n}", 80, focus).id, reaction)


def topics(session: Session, *stated: str) -> list[str]:
    return [s.topic for s in suggestions(session, stated)]


def test_a_field_two_liked_jobs_share_is_suggested_most_liked_first(session: Session) -> None:
    like(session, "Computer vision, robotics", 2)
    like(session, "computer vision", reaction="applied")
    like(session, "Sales tools")
    like(session, "ad tech", 3, "not_interested")
    found = suggestions(session, [])
    assert [(s.topic, s.jobs) for s in found] == [("computer vision", 3), ("robotics", 2)]


def test_what_the_profile_already_covers_is_not_asked_about(session: Session) -> None:
    like(session, "computer vision", 2)
    like(session, "marine robotics", 2)
    assert topics(session, "Robotics") == ["computer vision"]
    assert topics(session, "Vision") == ["marine robotics"]


def test_a_changed_reaction_and_a_copy_of_a_job_do_not_count(session: Session) -> None:
    first, second, copy = (add(session, f"Maps {n}", 80, "geospatial") for n in range(3))
    copy.duplicate_of_id = second.id
    session.commit()
    for job in (first, second, copy):
        react(session, job.id, "interested")
    react(session, first.id, "not_interested")
    assert topics(session) == []


def test_nothing_counts_until_confirmed_and_a_no_is_final(session: Session) -> None:
    like(session, "computer vision", 2)
    like(session, "robotics", 2)
    doc = ProfileDoc(name="Jane Sample", interests=["Chess"])
    assert with_confirmed(session, doc) is doc
    assert answer(session, "computer vision", True, doc.interests)
    assert answer(session, "robotics", False, doc.interests)
    assert not answer(session, "anything typed by hand", True, doc.interests)
    assert topics(session) == [] and confirmed_interests(session) == ["computer vision"]
    assert with_confirmed(session, doc).interests == ["Chess", "computer vision"]
    assert doc.interests == ["Chess"]
    assert answer(session, "computer vision", False, doc.interests)  # removed again
    assert with_confirmed(session, doc) is doc and topics(session) == []
    assert session.query(InterestAnswer).count() == 2


@pytest.mark.parametrize(
    "focus, expected",
    [
        ("Applied ML, Computer  Vision", ["computer vision"]),
        ("robotics and controls / firmware", ["robotics", "controls", "firmware"]),
        ("", []),
        ("software engineering", []),  # says nothing about the field
        ("x" * 500, ["x" * 120]),
    ],
)
def test_splitting_topics(focus: str, expected: list[str]) -> None:
    found = split_topics(focus)
    assert [topic for topic in found if topic != "applied ml"] == expected


def test_old_reactions_still_count(session: Session) -> None:
    like(session, "robotics", 2)
    for row in session.query(Feedback):
        row.created_at = utcnow() - timedelta(days=200)
    session.commit()
    assert topics(session) == ["robotics"]
