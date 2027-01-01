"""Interests suggested by the user's reactions, for them to confirm (CH-249, ADR-0052).

When several jobs the user liked are about the same field, and it isn't among the interests in
`profile.md`, the Profile page asks whether it belongs there. Nothing counts until the user
confirms; a confirmed interest is then used like a stated one. A "not right" is remembered, so the
question is asked once. No model is called, and `profile.md` is never edited.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from careerhub.core.models import Feedback, InterestAnswer, Job
from careerhub.modules.jobs.explore import phrase, role_focus, topic_words
from careerhub.profile.models import ProfileDoc

#: How many liked jobs must share a field before it is suggested.
ENOUGH_JOBS = 2
MAX_SUGGESTIONS = 5
MAX_LENGTH = 120


@dataclass(frozen=True)
class Suggestion:
    """A field the user seems to like, and how many liked jobs are about it."""

    topic: str
    jobs: int


def split_topics(focus: str) -> list[str]:
    """Split a posting's field, such as "applied ML, computer vision", into separate topics."""
    parts = (" ".join(part.split()) for part in re.split(r"[,;/|]| and ", focus.lower()))
    return [part[:MAX_LENGTH] for part in parts if topic_words(part)]


def _liked_topics(session: Session) -> dict[str, set[str]]:
    """Return each topic of the jobs whose newest reaction is Interested or Applied."""
    newest = select(func.max(Feedback.id)).group_by(Feedback.job_id)
    liked = session.scalars(
        select(Job)
        .join(Feedback, Feedback.job_id == Job.id)
        .where(Feedback.id.in_(newest), Feedback.reaction != "not_interested")
    )
    found: dict[str, set[str]] = {}
    for job in liked:
        linked = session.get(Job, job.duplicate_of_id) if job.duplicate_of_id else None
        original = linked or job
        for topic in split_topics(role_focus(job)):
            # The same job seen at two sources, or posted again, is one job (CH-345). So are two
            # openings of one role: liking both says little more about the field than liking one.
            found.setdefault(topic, set()).add(original.dedupe_key)
    return found


def _covers(stated: str, topic: str) -> bool:
    """Say whether a stated interest already includes `topic`: "robotics", "medical robotics".

    "Data science" has one telling word, "science", and doesn't include climate science (CH-338).
    """
    words = topic_words(stated)
    if words == {"science"}:
        ours, theirs = f" {phrase(stated)} ", f" {phrase(topic)} "
        return ours in theirs or theirs in ours  # "applied data science"
    return bool(words) and words <= topic_words(topic)


def suggestions(session: Session, stated: Iterable[str]) -> list[Suggestion]:
    """Return fields to ask about, the most liked first."""
    answered = {row.topic for row in session.scalars(select(InterestAnswer))}
    known = [*stated, *confirmed_interests(session)]
    found = [
        Suggestion(topic, len(jobs))
        for topic, jobs in _liked_topics(session).items()
        if len(jobs) >= ENOUGH_JOBS
        and topic not in answered
        and not any(_covers(text, topic) for text in known)
    ]
    return sorted(found, key=lambda s: (-s.jobs, s.topic))[:MAX_SUGGESTIONS]


def confirmed_interests(session: Session) -> list[str]:
    """Return the interests the user confirmed, oldest first."""
    return list(
        session.scalars(
            select(InterestAnswer.topic)
            .where(InterestAnswer.confirmed.is_(True))
            .order_by(InterestAnswer.id)
        )
    )


def answer(session: Session, topic: str, confirmed: bool, stated: Iterable[str]) -> bool:
    """Save the user's answer about a suggested or already answered topic; False for any other."""
    row = session.scalars(select(InterestAnswer).where(InterestAnswer.topic == topic)).first()
    if row is None:
        if topic not in {s.topic for s in suggestions(session, stated)}:
            return False
        row = InterestAnswer(topic=topic)
        session.add(row)
    row.confirmed = confirmed
    session.commit()
    return True


def with_confirmed(session: Session, doc: ProfileDoc) -> ProfileDoc:
    """Return `doc` with the confirmed interests added to the stated ones."""
    stated = {interest.strip().lower() for interest in doc.interests}
    extra = [topic for topic in confirmed_interests(session) if topic not in stated]
    return doc.model_copy(update={"interests": [*doc.interests, *extra]}) if extra else doc
