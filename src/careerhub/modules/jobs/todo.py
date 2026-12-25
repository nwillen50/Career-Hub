"""Which ranked jobs still need the user (CH-291).

Once a job is applied for, turned down or tracked, Today moves on to the next one. Everything that
says "your top jobs" (the shortlist page, tailoring notes, questions) must mean the same ones.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from careerhub.core.models import Assessment, Job
from careerhub.modules.jobs.reactions import handled_job_ids, settled_job_ids
from careerhub.modules.jobs.scoring import current_rank_adjustments, ranked_jobs

#: More than any list holds.
_EVERY_JOB = 1_000_000


def undecided_jobs(
    session: Session, limit: int, now: datetime | None = None
) -> list[tuple[Job, Assessment]]:
    """Return the best ranked jobs the user has not reacted to or tracked: the ones on Today."""
    handled = handled_job_ids(session)
    ranked = ranked_jobs(session, limit + len(handled), now=now, **current_rank_adjustments())
    return [row for row in ranked if row[0].id not in handled][:limit]


def jobs_to_prepare(session: Session, limit: int) -> list[tuple[Job, Assessment]]:
    """Return the ranked jobs worth tailoring for, those the user chose first.

    Up to `limit` that are Interested or Reached out, then up to `limit` still on Today.
    """
    handled, settled = handled_job_ids(session), settled_job_ids(session)
    # All of them: a job you marked Interested in Browse may be far down the list.
    ranked = ranked_jobs(session, _EVERY_JOB, **current_rank_adjustments())
    chosen = [row for row in ranked if row[0].id in handled - settled]
    return chosen[:limit] + [row for row in ranked if row[0].id not in handled][:limit]
