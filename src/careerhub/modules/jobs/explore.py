"""One job a day outside the user's usual matches (CH-242, ADR-0051; PRD "Explore").

No model is called. The pick comes from jobs that passed the user's filters and scored well enough,
but are not among the top jobs. The best one is about a field that the user has not stated and that
the top jobs and earlier "interested" jobs don't cover; failing that, it is at a company they have
not dealt with. A field they turned down ("not interested: field") is never picked. If nothing
qualifies there is no pick: a dull pick would teach the user to ignore them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from careerhub.core.models import Assessment, ExplorationPick, Feedback, Job
from careerhub.modules.jobs.places import drop_accents
from careerhub.modules.jobs.reactions import handled_job_ids
from careerhub.modules.jobs.scoring import current_rank_adjustments, ranked_jobs

#: How many of the best jobs count as "the usual": the ones Today shows.
USUAL = 5
#: How far down the ranking to look for a pick.
MAX_SCAN = 300
#: Words that say little about a field.
_COMMON = frozenset(
    "and the for with new general other software engineer engineering developer development "
    "systems system technology technical team work role applied tools data".split()
)


def topic_words(text: object) -> set[str]:
    """Return the telling words of a field such as "applied ML, computer vision"."""
    if not isinstance(text, str):
        return set()
    return {
        word
        for word in re.findall(r"[a-z0-9+#]+", drop_accents(text))
        if len(word) > 1 and word not in _COMMON
    }


def role_focus(job: Job) -> str:
    """Return the field a posting is about, as it was read from the text, or ""."""
    fields = (job.structured_fields or {}).get("fields") or {}
    return str(fields.get("role_focus") or "").strip()


def _reacted(session: Session) -> tuple[set[str], set[str], set[int]]:
    """Return (words of fields liked, words of fields turned down, companies reacted to)."""
    newest = select(func.max(Feedback.id)).group_by(Feedback.job_id)
    liked: set[str] = set()
    refused: set[str] = set()
    companies: set[int] = set()
    for reaction, job in session.execute(
        select(Feedback, Job).join(Job, Job.id == Feedback.job_id).where(Feedback.id.in_(newest))
    ):
        companies.add(job.company_id)
        words = topic_words(role_focus(job))
        if reaction.reaction != "not_interested":
            liked |= words
        elif reaction.reason == "field":
            refused |= words
    return liked, refused - liked, companies


def choose(
    session: Session, interests: Iterable[str], count: int, min_score: float
) -> list[tuple[Job, str]]:
    """Return up to `count` (job, reason) picks, the most different and best-scored first."""
    handled = handled_job_ids(session)
    already = set(session.scalars(select(ExplorationPick.job_id)))
    ranked: list[tuple[Job, Assessment]] = [
        row
        for row in ranked_jobs(session, MAX_SCAN + len(handled), **current_rank_adjustments())
        if row[0].id not in handled
    ]
    usual, rest = ranked[:USUAL], ranked[USUAL:]
    liked, refused, companies = _reacted(session)
    familiar = set(liked)
    for text in (*interests, *(role_focus(job) for job, _ in usual)):
        familiar |= topic_words(text)
    companies |= {job.company_id for job, _ in usual}
    new_field: list[tuple[Job, str]] = []
    new_company: list[tuple[Job, str]] = []
    for job, assessment in rest:  # already best first
        words = topic_words(role_focus(job))
        if job.id in already or (assessment.fit_score or 0) < min_score or words & refused:
            continue
        if words and not words & familiar:
            new_field.append((job, f"A different field from your top jobs: {role_focus(job)}."))
        elif job.company_id not in companies:
            new_company.append((job, f"A company you haven't looked at yet: {job.company.name}."))
    picks: list[tuple[Job, str]] = []
    for job, reason in (*new_field, *new_company):
        if len(picks) < count and job.company_id not in {j.company_id for j, _ in picks}:
            picks.append((job, reason[:300]))
    return picks


def pick_for(
    session: Session, day: date, interests: Iterable[str], count: int, min_score: float
) -> int:
    """Save `day`'s picks unless it already has them; return how many were added."""
    if count < 1 or session.scalar(
        select(func.count()).select_from(ExplorationPick).where(ExplorationPick.picked_on == day)
    ):
        return 0
    picks = choose(session, interests, count, min_score)
    session.add_all(ExplorationPick(job_id=job.id, picked_on=day, reason=r) for job, r in picks)
    session.commit()
    return len(picks)


def current_picks(session: Session, shown: Iterable[int] = ()) -> list[tuple[Job, str]]:
    """Return the newest day's picks still worth showing: open, not handled, not in `shown`."""
    newest = session.scalar(select(func.max(ExplorationPick.picked_on)))
    if newest is None:
        return []
    hide = handled_job_ids(session) | set(shown)
    rows = session.execute(
        select(Job, ExplorationPick.reason)
        .join(ExplorationPick, ExplorationPick.job_id == Job.id)
        .where(ExplorationPick.picked_on == newest, Job.status != "closed")
        .order_by(ExplorationPick.id)
    )
    return [(job, reason) for job, reason in rows if job.id not in hide]
