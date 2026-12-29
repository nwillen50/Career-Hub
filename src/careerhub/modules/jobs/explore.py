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
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from careerhub.core.models import Application, Assessment, ExplorationPick, Feedback, Job, utcnow
from careerhub.modules.jobs.age import deadline_passed
from careerhub.modules.jobs.places import drop_accents
from careerhub.modules.jobs.reactions import handled_job_ids
from careerhub.modules.jobs.scoring import current_rank_adjustments, ranked_jobs
from careerhub.modules.jobs.store import only_visible_copies

#: How many of the best jobs count as "the usual": the ones Today shows.
USUAL = 5
#: How far down the ranking to look for a pick.
MAX_SCAN = 300
#: How many days a pick stays on Today when no newer one replaces it: the day itself and the next.
SHOWN_FOR = timedelta(days=1)
#: Words that say little about a field.
_COMMON = frozenset(
    "and the for with new general other software engineer engineering developer development "
    "systems system technology technical team work role applied tools data "
    "computer intelligence".split()  # from the short forms below: AI and BI are different fields
)
#: Fields that are usually shortened: "applied ML" is about machine learning (CH-297).
_SHORT_FOR = {
    "ai": "artificial intelligence",
    "bi": "business intelligence",
    "cv": "computer vision",
    "hci": "human computer interaction",
    "ml": "machine learning",
    "nlp": "natural language processing",
    "llm": "language models",
    "llms": "language models",
    "rl": "reinforcement learning",
    "ux": "user experience",
}


def topic_words(text: object) -> set[str]:
    """Return the telling words of a field such as "applied ML, computer vision"."""
    if not isinstance(text, str):
        return set()
    return {
        word
        for token in re.findall(r"[a-z0-9+#]+", drop_accents(text))
        for word in _SHORT_FOR.get(token, token).split()
        if len(word) > 1 and word not in _COMMON
    }


def _phrase(text: str) -> str:
    """Return a field's name in a form that can be compared, common words included."""
    return " ".join(re.findall(r"[a-z0-9+#]+", drop_accents(text)))


def role_focus(job: Job) -> str:
    """Return the field a posting is about, as it was read from the text, or ""."""
    fields = (job.structured_fields or {}).get("fields") or {}
    return str(fields.get("role_focus") or "").strip()


def _reacted(session: Session) -> tuple[set[str], set[str], set[int]]:
    """Return (fields liked, fields turned down, companies reacted to or tracked).

    A field counts by its telling words and by its whole name, so that turning down "data
    engineering", which has only common words, still counts.
    """
    newest = select(func.max(Feedback.id)).group_by(Feedback.job_id)
    liked: set[str] = set()
    refused: set[str] = set()
    companies = set(
        session.scalars(select(Job.company_id).join(Application, Application.job_id == Job.id))
    )
    for reaction, job in session.execute(
        select(Feedback, Job).join(Job, Job.id == Feedback.job_id).where(Feedback.id.in_(newest))
    ):
        companies.add(job.company_id)
        words = topic_words(role_focus(job)) | ({_phrase(role_focus(job))} - {""})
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
    # A posting listed twice, or posted again, is the same job: compare what it is, not its number.
    picked = select(ExplorationPick.job_id)
    already = set(
        session.scalars(select(Job.dedupe_key).where(Job.id.in_(picked) | Job.id.in_(handled)))
    )
    now, adjustments = utcnow(), current_rank_adjustments()
    ranked: list[tuple[Job, Assessment]] = [
        row
        for row in ranked_jobs(session, MAX_SCAN + len(handled), **adjustments)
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
        if deadline_passed(job, now, adjustments["zone"]):
            continue
        if job.dedupe_key in already or (assessment.fit_score or 0) < min_score:
            continue
        if (words | {_phrase(role_focus(job))}) & refused:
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


def current_picks(
    session: Session,
    today: date,
    count: int,
    shown: Iterable[int] = (),
    handled: set[int] | None = None,
) -> list[tuple[Job, str]]:
    """Return up to `count` of the newest picks still worth showing on `today` (the user's day).

    A pick must still pass the filters and be open, with no deadline that has passed, and not be
    handled or in `shown`, also not under another posting of the same job. Picks older than
    yesterday's are gone: they are not news. A caller that has `handled_job_ids` already passes
    them as `handled`.
    """
    newest = session.scalar(select(func.max(ExplorationPick.picked_on)))
    if newest is None or newest < today - SHOWN_FOR:
        return []
    hide = (handled_job_ids(session) if handled is None else handled) | set(shown)
    keys = set(session.scalars(select(Job.dedupe_key).where(Job.id.in_(hide))))
    picked = only_visible_copies(
        select(Job, ExplorationPick.reason)
        .join(ExplorationPick, ExplorationPick.job_id == Job.id)
        .join(Assessment, Assessment.job_id == Job.id)
        .where(
            ExplorationPick.picked_on == newest,
            Job.status != "closed",
            Assessment.filter_passed.is_(True),
        )
        .order_by(ExplorationPick.id)
    )
    rows = session.execute(picked)
    midnight = datetime.combine(today, time(), UTC)  # `today` is the user's day already
    return [
        (job, reason)
        for job, reason in rows
        if not {job.id, job.duplicate_of_id} & hide
        and job.dedupe_key not in keys
        and not deadline_passed(job, midnight, UTC)
    ][:count]
