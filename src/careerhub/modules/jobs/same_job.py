"""Which postings are the same job (CH-260).

One job can have several rows: another source's posting of it, and a new posting at the same source
after the first one closed (a repost). A reaction or a tracked status belongs to one row, so code
that asks "has the user dealt with this job?" adds the others here. Two open postings with one title
at one source are two openings, not one job (ADR-0011).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.models import Job
from careerhub.modules.jobs.store import squash


def with_other_postings(
    session: Session, job_ids: Collection[int], reposts: bool = False
) -> set[int]:
    """Return `job_ids` plus every other source's posting of those jobs.

    With `reposts`, also the postings that came at the same source after one of them closed.
    """
    found = set(job_ids)
    if not found:
        return found
    companies = select(Job.company_id).where(Job.id.in_(found))
    rows = session.execute(
        select(
            Job.id, Job.source_id, Job.company_id, Job.title, Job.location, Job.status,
            Job.first_seen_at, Job.last_seen_at, Job.dedupe_key, Job.duplicate_of_id,
        ).where(Job.company_id.in_(companies))
    ).all()  # fmt: skip
    links = {row.id: row.duplicate_of_id for row in rows}

    def role(row: Any) -> tuple[int, int, str, str]:
        return row.source_id, row.company_id, squash(row.title), squash(row.location)

    def original(job_id: int) -> int:
        seen = {job_id}
        while (linked := links.get(job_id)) is not None and linked not in seen:
            job_id = linked
            seen.add(job_id)
        return job_id

    def same(row: Any, known: Any) -> bool:
        """Say whether `row` is the job of `known`, a posting already found."""
        later = known.status == "closed" and row.first_seen_at > known.last_seen_at
        if later and not reposts:
            return False
        if original(row.id) == original(known.id):
            return True
        if row.source_id != known.source_id:
            return bool(row.dedupe_key == known.dedupe_key)
        return later and role(row) == role(known)

    # A posting can be the same as `known` only in one of these groups, so compare within them.
    groups = defaultdict(list)
    for row in rows:
        for group in (original(row.id), row.dedupe_key, role(row)):
            groups[group].append(row)
    waiting = [row for row in rows if row.id in found]
    while waiting:  # a repost can have copies of its own, so what is added is looked up too
        known = waiting.pop()
        for group in (original(known.id), known.dedupe_key, role(known)):
            for row in groups[group]:
                if row.id not in found and same(row, known):
                    found.add(row.id)
                    waiting.append(row)
    return found
