"""The weekly plan: suggested work blocks placed in free time, within the weekly time budget.

Pure code, no model. It only *suggests*: nothing is written to a calendar or sent anywhere (putting
blocks on the calendar after the user approves is a later feature).

Rules:

- Jobs the user marked Interested get the week's budget first, then the ones that are only ranked.
- Within the budget, tasks are placed most urgent first: soonest deadline, then highest fit score.
- Each task goes in the earliest free gap that can hold it, and never past its deadline.
- Total planned time never exceeds the weekly budget, and no single day gets more than half of it,
  so work spreads across the week instead of piling into one day.
- A task that doesn't fit is listed in `unplaced` with the reason, never dropped silently.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo

from sqlalchemy import select
from sqlalchemy.orm import Session, aliased

from careerhub.core.models import Application, Interaction, Job, Person, PlanBlock, utcnow
from careerhub.modules.jobs.applications import TO_APPLY_STATUSES, open_posting
from careerhub.modules.jobs.reactions import settled_job_ids
from careerhub.modules.jobs.same_job import with_other_postings
from careerhub.modules.jobs.scoring import current_rank_adjustments, ranked_jobs
from careerhub.modules.network import warm_paths
from careerhub.modules.plan.freebusy import Interval
from careerhub.profile.models import PlanSettings

#: The plan's defaults live in `PlanSettings` (preferences.yaml, `plan:`); these are its values for
#: callers that pass nothing.
DEFAULTS = PlanSettings()

#: After any logged contact with someone at a company, no new message there is planned this long.
MESSAGE_PAUSE = timedelta(days=30)


@dataclass(frozen=True)
class PlanTask:
    """Something worth doing this week."""

    title: str
    minutes: int
    #: Higher is more important (the job's fit score).
    priority: float = 0.0
    due: datetime | None = None
    #: What kind of work it is, and for which job, so a kept plan can follow it (CH-241).
    kind: str = "apply"
    job_id: int | None = None
    #: The user marked the job Interested, so it goes before jobs that are only ranked.
    chosen: bool = False


@dataclass(frozen=True)
class PlannedBlock:
    """A task placed at a time."""

    task: PlanTask
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Unplaced:
    """A task that couldn't be scheduled, and why."""

    task: PlanTask
    reason: str


@dataclass
class WeekPlan:
    """The result: blocks in time order, what didn't fit, and the budget numbers."""

    budget_minutes: int
    blocks: list[PlannedBlock] = field(default_factory=list)
    unplaced: list[Unplaced] = field(default_factory=list)
    #: Things that went wrong while planning (for example the calendar could not be read).
    problems: list[str] = field(default_factory=list)

    @property
    def planned_minutes(self) -> int:
        """Total minutes in the blocks."""
        return sum(int((b.end - b.start).total_seconds() // 60) for b in self.blocks)


def plan_week(
    tasks: list[PlanTask],
    free: list[Interval],
    budget_minutes: int,
    zone: tzinfo,
    daily_share: float = DEFAULTS.daily_share,
) -> WeekPlan:
    """Place `tasks` into the `free` gaps without passing the budget. See the module rules."""

    def urgency(task: PlanTask) -> tuple[bool, datetime, bool, float]:
        due = task.due or datetime.max.replace(tzinfo=UTC)
        return task.due is None, due, not task.chosen, -task.priority

    chosen_first = sorted(tasks, key=lambda task: (not task.chosen, *urgency(task)))
    # A message mustn't take the time that its own application needs (CH-352).
    needs = {task.job_id: task.minutes for task in tasks if task.kind == "apply"}
    too_much = [
        task
        for task in chosen_first
        if task.kind == "outreach"
        and task.minutes <= budget_minutes < task.minutes + needs.get(task.job_id, 0)
    ]
    chosen_first = [*(task for task in chosen_first if task not in too_much), *too_much]
    picked: list[PlanTask] = []
    for task in chosen_first:
        if sum(t.minutes for t in picked) + task.minutes <= budget_minutes:
            picked.append(task)
    # A job due today goes before one with no deadline, when the budget has room for both (CH-315).
    by_deadline = [
        *sorted(picked, key=urgency),
        *(task for task in chosen_first if task not in picked),
    ]
    plan = _place(by_deadline, free, budget_minutes, zone, daily_share)
    if any(missed.task.chosen for missed in plan.unplaced):
        other = _place(chosen_first, free, budget_minutes, zone, daily_share)
        if not _chosen(other) <= _chosen(plan):
            return other  # no ranked job may take the place of one the user chose
    return plan


def _chosen(plan: WeekPlan) -> set[PlanTask]:
    """Return the planned tasks for jobs the user chose."""
    return {block.task for block in plan.blocks if block.task.chosen}


def _place(
    ordered: list[PlanTask],
    free: list[Interval],
    budget_minutes: int,
    zone: tzinfo,
    daily_share: float,
) -> WeekPlan:
    """Give each task, in this order, the earliest free time it fits in."""
    plan = WeekPlan(budget_minutes)
    gaps = sorted(free, key=lambda gap: gap.start)
    cursors = [gap.start for gap in gaps]
    per_day: dict[date, int] = {}
    # The cap spreads work across days, but must never be smaller than the longest task.
    daily_cap = max(int(budget_minutes * daily_share), *(t.minutes for t in ordered), 0)
    for task in ordered:
        if plan.planned_minutes + task.minutes > budget_minutes:
            left = plan.planned_minutes < budget_minutes
            why = "is too short for it now" if left else "is used up"
            plan.unplaced.append(Unplaced(task, f"the weekly time budget {why}"))
            continue
        spot = _find_spot(task, gaps, cursors, per_day, daily_cap, zone)
        if isinstance(spot, str):
            plan.unplaced.append(Unplaced(task, spot))
            continue
        index, start = spot
        end = start + timedelta(minutes=task.minutes)
        cursors[index] = end
        day = start.astimezone(zone).date()
        per_day[day] = per_day.get(day, 0) + task.minutes
        plan.blocks.append(PlannedBlock(task, start, end))
    plan.blocks.sort(key=lambda block: block.start)
    return plan


def _find_spot(
    task: PlanTask,
    gaps: list[Interval],
    cursors: list[datetime],
    per_day: dict[date, int],
    daily_cap: int,
    zone: tzinfo,
) -> tuple[int, datetime] | str:
    """Return (gap index, start time) for the earliest fit, or the reason there is none."""
    reason, full_days = "no free time is long enough", False
    need = timedelta(minutes=task.minutes)
    for index, gap in enumerate(gaps):
        start = cursors[index]
        if gap.end - start < need:
            continue
        if task.due is not None and start + need > task.due:
            reason = "no free time before its deadline"
            continue
        day = start.astimezone(zone).date()
        if per_day.get(day, 0) + task.minutes > daily_cap:
            full_days = True
            continue
        return index, start
    # Said even when later gaps are past the deadline: `daily_share` can be changed (CH-344).
    return "the free time left is on days that already have enough planned" if full_days else reason


#: More jobs than anyone has: the ranking is read whole, because many may have to be skipped.
_EVERY_JOB = 1_000_000


def end_of_day(day: date, zone: tzinfo) -> datetime:
    """Return the last instant of `day` in `zone`, as a UTC time (for deadlines)."""
    return datetime.combine(day, time(23, 59), zone).astimezone(UTC)


def _in_time(due: datetime | None, minutes: int, free: Sequence[Interval] | None) -> bool:
    """Say whether some free time is long enough before `due` (always, if `free` isn't given)."""
    if due is None or free is None:
        return True
    need = timedelta(minutes=minutes)
    return any(min(gap.end, due) - gap.start >= need for gap in free)


def build_tasks(
    session: Session,
    zone: tzinfo,
    plan: PlanSettings | None = None,
    now: datetime | None = None,
    free: Sequence[Interval] | None = None,
) -> list[PlanTask]:
    """Turn the shortlist into tasks: apply to each job, and reach out first if you know someone.

    A job that no `free` time can reach before its deadline is still listed, so the plan can say so,
    but it doesn't count toward `tasks_per_plan`.
    """
    plan = plan or DEFAULTS
    now = now or utcnow()
    tasks: list[PlanTask] = []
    # A job already reacted to (applied, not interested...) is not planned again (CH-143 review).
    done = settled_job_ids(session)
    # Companies whose message the user marked done in a kept plan are not suggested again (CH-241).
    messaged = set(
        session.scalars(
            select(Job.company_id)
            .join(PlanBlock, PlanBlock.job_id == Job.id)
            .where(
                PlanBlock.kind == "outreach",
                PlanBlock.done_at.is_not(None),
                PlanBlock.replaced_at.is_(None),  # not one a logged contact finished (below)
            )
        )
    )
    # Nor are those where the Tracker says "reached out", or a contact was logged lately (CH-288).
    messaged |= set(
        session.scalars(
            select(Job.company_id)
            .join(Application, Application.job_id == Job.id)
            .where(Application.status == "reached_out")
        )
    )
    messaged |= set(
        session.scalars(
            select(Person.company_id)
            .join(Interaction, Interaction.person_id == Person.id)
            .where(Person.company_id.is_not(None), Interaction.occurred_at > now - MESSAGE_PAUSE)
        )
    )
    # Nor is an application the user marked done, also under another source's posting of the job.
    # One that only the Tracker finished has `replaced_at` too: there the Tracker decides, so a
    # correction ("Applied" by mistake) brings the job back.
    applied = select(PlanBlock.job_id).where(
        PlanBlock.kind == "apply", PlanBlock.done_at.is_not(None), PlanBlock.replaced_at.is_(None)
    )
    finished = aliased(Job)
    copies = (  # two postings with one title at the same source are two openings (ADR-0011)
        select(Job.id)
        .join(finished, finished.dedupe_key == Job.dedupe_key)
        .where(finished.id.in_(applied), finished.source_id != Job.source_id)
    )
    marked = {job_id for job_id in session.scalars(applied) if job_id is not None}
    # A search site's posting of the other opening has the same title too, and stays (CH-361).
    same = with_other_postings(session, marked, reposts=True)
    done |= marked | (set(session.scalars(copies)) & same)
    outreach: dict[int, PlanTask] = {}
    # Boards often keep listing a job after its deadline. It can't be planned any more, and must not
    # take the place of one that can (CH-279).
    ranked = ranked_jobs(session, _EVERY_JOB, now=now, **current_rank_adjustments())
    todo = [
        (job, assessment, due)
        for job, assessment in ranked
        if job.id not in done
        and ((due := _deadline(job.structured_fields, zone)) is None or due >= now)
    ]
    # The jobs the user chose come first, and of those the ones that close this week (CH-296).
    chosen = _chosen_jobs(session)
    # By posting, not by title: another opening with the same title is another job.
    known = {job.id for job, _, _ in todo}
    wanted = with_other_postings(session, {job.id for job in chosen})
    waiting: list[tuple[Job, float, datetime | None]] = [
        (job, assessment.fit_score or 0.0, due) for job, assessment, due in todo
    ]
    added: set[int] = set()
    for job in chosen:  # one with no score yet, or that no longer passes the filters
        due = _deadline(job.structured_fields, zone)
        if job.id in done or (due is not None and due < now):
            continue
        if not with_other_postings(session, {job.id}) & (known | added):  # at another site (CH-303)
            added.add(job.id)
            waiting.append((job, 0.0, due))
    week = now + timedelta(days=7)
    waiting.sort(
        key=lambda row: (
            row[0].id not in wanted,
            not (row[0].id in wanted and row[2] is not None and row[2] <= week),
        )
    )
    first = waiting[: plan.tasks_per_plan]
    late = [row for row in first if not _in_time(row[2], plan.apply_minutes, free)]
    in_time = [row for row in waiting if _in_time(row[2], plan.apply_minutes, free)]
    for job, score, due in [*late, *in_time[: plan.tasks_per_plan]]:
        mine = job.id in wanted
        label = f"{job.title} at {job.company.name}"
        tasks.append(
            PlanTask(f"Apply: {label}", plan.apply_minutes, score, due, "apply", job.id, mine)
        )
        contacts = [p for p in warm_paths(session, job.company_id, limit=1) if p.strength > 0]
        if not contacts or job.company_id in messaged:
            continue
        # Outreach before applying, so a referral can still help; due a day earlier.
        # The day before by the calendar: 24 hours is not a day when the clocks change.
        eve = due.astimezone(zone).date() - timedelta(days=1) if due else None
        early = end_of_day(eve, zone) if eve else None
        title = f"Message {contacts[0].name} about {job.company.name}"
        minutes = plan.outreach_minutes
        task = PlanTask(title, minutes, score + 1, early, "outreach", job.id, mine)
        # One message covers every job at the company: keep the one that is due first, among those
        # that can still be sent in time.
        other = outreach.get(job.company_id)
        if other is None or _message_order(task, now, free) < _message_order(other, now, free):
            other, task = task, other or task
        # It serves the job the user chose too, so it keeps that job's place in the week.
        outreach[job.company_id] = replace(other, chosen=other.chosen or task.chosen)
    tasks += outreach.values()
    return tasks


def stated_due(block: PlanBlock, job: Job | None, zone: tzinfo) -> date | None:
    """Return the day a kept block is due, by the date its posting states.

    The saved time is the end of that day where the user was, which is the next day further east
    (CH-352). A message is due the day before.
    """
    due = _deadline(job.structured_fields, UTC) if job is not None else None
    if due is None or due.year == 9999:  # "9999-12-31" means open until filled
        return block.due.astimezone(zone).date() if block.due else None
    return due.date() - timedelta(days=block.kind == "outreach")


def _chosen_jobs(session: Session) -> list[Job]:
    """Return the open jobs in the Tracker that the user still has to apply to.

    When only the tracked posting closed, another open one of the job stands for it (CH-352).
    """
    tracked = session.scalars(
        select(Job)
        .join(Application, Application.job_id == Job.id)
        .where(Application.status.in_(TO_APPLY_STATUSES))
        .order_by(Job.id)
    )
    standing = (open_posting(session, job) for job in tracked)
    return list(dict.fromkeys(job for job in standing if job is not None))


def _message_order(
    task: PlanTask, now: datetime, free: Sequence[Interval] | None = None
) -> tuple[int, float]:
    """Sort key for a company's possible messages: due soonest, then no deadline, then too late."""
    if task.due is None:
        return 1, 0.0
    late = task.due - timedelta(minutes=task.minutes) <= now
    late = late or not _in_time(task.due, task.minutes, free)  # 21:30, with work until 21:00
    return (2 if late else 0), task.due.timestamp()


def _deadline(structured: dict[str, object], zone: tzinfo) -> datetime | None:
    """Read the extracted application deadline (a YYYY-MM-DD string), if there is one."""
    fields = structured.get("fields")
    raw = fields.get("deadline") if isinstance(fields, dict) else None
    try:
        return end_of_day(date.fromisoformat(str(raw)), zone) if raw else None
    except (ValueError, OverflowError):  # "9999-12-31", for "open until filled"
        return None
