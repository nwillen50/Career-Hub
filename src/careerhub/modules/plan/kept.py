"""Keep a week's plan and follow progress against it (CH-241, ADR-0050).

`suggest_week` works a plan out again on every visit, so it shifts. Once the user keeps a plan, its
blocks are saved and stay put for seven days; the user marks each one done. An "Apply" block is also
done once the job is Applied (or further) in the Tracker, so nothing is entered twice. Nothing here
writes to a calendar or sends anything, and nothing is deleted.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from careerhub.core.localtime import user_day
from careerhub.core.models import Application, Assessment, Interaction, Job, Person, PlanBlock
from careerhub.modules.jobs.applications import TO_APPLY_STATUSES, open_posting
from careerhub.modules.jobs.reactions import applied_job_ids, settled_job_ids
from careerhub.modules.jobs.same_job import with_other_postings
from careerhub.modules.plan.weekly import WeekPlan

PLAN_LENGTH = timedelta(days=7)
#: "dropped": the job is no longer of interest, so the block counts neither way.
State = Literal["open", "done", "dropped"]


@dataclass(frozen=True)
class KeptBlock:
    """A saved block and where it stands."""

    block: PlanBlock
    state: State
    #: True when the Tracker, not a button here, says it is done.
    from_tracker: bool = False

    @property
    def minutes(self) -> int:
        """How long the block is."""
        return int((self.block.ends_at - self.block.starts_at).total_seconds() // 60)


@dataclass(frozen=True)
class Progress:
    """How much of a kept plan is done."""

    done: int
    total: int
    done_minutes: int
    total_minutes: int


def keep_plan(session: Session, plan: WeekPlan, now: datetime) -> int:
    """Save `plan`'s blocks as this week's plan, replacing unfinished ones; return how many."""
    start_over(session, now)
    for placed in plan.blocks:
        task = placed.task
        session.add(
            PlanBlock(
                kind=task.kind,
                job_id=task.job_id,
                title=task.title,
                starts_at=placed.start,
                ends_at=placed.end,
                due=task.due,
                kept_at=now,
                plan_until=now + PLAN_LENGTH,
            )
        )
    session.commit()
    return len(plan.blocks)


def kept_blocks(session: Session, now: datetime) -> list[KeptBlock]:
    """Return this week's kept plan in time order, with each block's state (or nothing)."""
    rows = session.scalars(
        select(PlanBlock)
        .where(PlanBlock.replaced_at.is_(None), PlanBlock.plan_until > now)
        .order_by(PlanBlock.starts_at, PlanBlock.id)
    ).all()
    applied, settled = applied_job_ids(session), settled_job_ids(session)
    ids = {block.job_id for block in rows}
    company: dict[int | None, int] = {}
    gone = set(settled)  # not interested, posting closed, hidden, or applied already
    for job in session.scalars(select(Job).where(Job.id.in_(ids))):
        company[job.id] = job.company_id
        if open_posting(session, job) is None:
            gone.add(job.id)
    # Hidden by the user's rules since, unless they chose the job, perhaps in another source's
    # posting of it (CH-347).
    hidden = set(
        session.scalars(
            select(Assessment.job_id).where(
                Assessment.job_id.in_(ids), Assessment.filter_passed.is_(False)
            )
        )
    )
    chosen = select(Application.job_id).where(Application.status.in_(TO_APPLY_STATUSES))
    if hidden:
        gone |= hidden - with_other_postings(session, set(session.scalars(chosen)))
    # One message covers every job at a company, so it counts while any of them is still to do.
    waiting = {
        company.get(block.job_id)
        for block in rows
        if block.kind == "apply" and block.done_at is None and block.job_id not in gone
    }
    contacted = _contacted(session, set(company.values()))
    found = []
    for block in rows:
        about = company.get(block.job_id)
        if block.done_at is not None:
            found.append(KeptBlock(block, "done"))
        elif block.kind == "apply" and block.job_id in applied:
            found.append(KeptBlock(block, "done", from_tracker=True))
        elif (
            block.kind == "outreach"
            and about in contacted
            and user_day(contacted[about]) >= user_day(block.kept_at)
        ):
            found.append(KeptBlock(block, "done", from_tracker=True))
        elif block.job_id in gone and not (block.kind == "outreach" and about in waiting):
            found.append(KeptBlock(block, "dropped"))
        else:
            found.append(KeptBlock(block, "open"))
    return found


def _contacted(session: Session, companies: set[int]) -> dict[int | None, datetime]:
    """Return when you last logged a contact with someone at each of these companies (CH-384)."""
    rows = session.execute(
        select(Person.company_id, func.max(Interaction.occurred_at))
        .join(Interaction, Interaction.person_id == Person.id)
        .where(Person.company_id.in_(companies))
        .group_by(Person.company_id)
    )
    return {company: when for company, when in rows}


def progress(blocks: list[KeptBlock]) -> Progress:
    """Add up what is done of the blocks that still count."""
    counted = [b for b in blocks if b.state != "dropped"]
    done = [b for b in counted if b.state == "done"]
    return Progress(
        len(done), len(counted), sum(b.minutes for b in done), sum(b.minutes for b in counted)
    )


def set_done(session: Session, block_id: int, done: bool, now: datetime) -> bool:
    """Mark a block of the current plan done, or not done; False if it isn't in that plan."""
    block = session.get(PlanBlock, block_id)
    if block is None or block.replaced_at is not None or block.plan_until <= now:
        return False
    block.done_at = (block.done_at or now) if done else None
    session.commit()
    return True


def start_over(session: Session, now: datetime) -> None:
    """Set the current plan's unfinished blocks aside, so a new plan can be suggested."""
    for kept in kept_blocks(session, now):
        if kept.state != "done":
            kept.block.replaced_at = now
        # A finished block stays on record, but the plan it belonged to is over.
        kept.block.plan_until = now
        if kept.from_tracker:
            # Both times mean "the Tracker finished it": it counts, but doesn't rule the job out.
            kept.block.done_at = kept.block.replaced_at = now
    session.commit()


def minutes_done_this_week(session: Session, now: datetime) -> int:
    """Return the minutes finished in plans whose seven days are not over yet.

    A plan made in the middle of a week fits what is left of it; the next week starts fresh,
    whenever the last blocks were finished. In the plan you keep now, what the Tracker finished
    counts too (CH-344).
    """
    rows = session.scalars(
        select(PlanBlock).where(
            PlanBlock.done_at.is_not(None), PlanBlock.kept_at > now - PLAN_LENGTH
        )
    )
    finished = sum(int((b.ends_at - b.starts_at).total_seconds() // 60) for b in rows)
    return finished + sum(kept.minutes for kept in kept_blocks(session, now) if kept.from_tracker)
