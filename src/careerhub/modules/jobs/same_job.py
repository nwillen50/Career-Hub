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
from careerhub.modules.jobs.store import first_place, squash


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
        return row.source_id, row.company_id, squash(row.title), first_place(row.location)

    def original(job_id: int) -> int:
        seen = {job_id}
        while (linked := links.get(job_id)) is not None and linked not in seen:
            job_id = linked
            seen.add(job_id)
        return job_id

    def reposted(earlier: Any, later: Any) -> bool:
        """Say whether `later` came after `earlier` had closed."""
        return bool(earlier.status == "closed" and later.first_seen_at > earlier.last_seen_at)

    linked_rows = defaultdict(list)
    for row in rows:
        linked_rows[original(row.id)].append(row)

    def belongs_to_another(row: Any, known: Any) -> bool:
        """Say whether `row` is linked to a second opening at the source of `known` (CH-360).

        A board has two openings, and a search site one posting, linked to the first. That posting
        is not a copy of the second, though all three have one title and place.
        """
        return any(
            other.source_id == known.source_id
            and other.id != known.id
            and not reposted(other, known)
            and not reposted(known, other)
            for other in linked_rows[original(row.id)]
        )

    def same(row: Any, known: Any) -> bool:
        """Say whether `row` is the job of `known`, a posting already in the group."""
        if reposted(known, row) and not reposts:
            return False
        if original(row.id) == original(known.id):
            return True
        if row.source_id != known.source_id:
            return bool(row.dedupe_key == known.dedupe_key) and not (
                belongs_to_another(row, known) or belongs_to_another(known, row)
            )
        return reposted(known, row) and role(row) == role(known)

    # A posting can be the same as `known` only in one of these lists, so compare within them.
    alike = defaultdict(list)
    for row in rows:
        for shared in (original(row.id), row.dedupe_key, role(row)):
            alike[shared].append(row)
    for start in [row for row in rows if row.id in found]:
        group, waiting = [start], [start]
        while waiting:  # a repost can have copies of its own, so what is added is looked up too
            known = waiting.pop()
            for shared in (original(known.id), known.dedupe_key, role(known)):
                for row in alike[shared]:
                    # Reached through another source's copy, a second posting at one source is still
                    # a second opening, unless one of the two is a repost of the other.
                    second_opening = any(
                        other.source_id == row.source_id
                        and not reposted(other, row)
                        and not reposted(row, other)
                        for other in group
                    )
                    if not second_opening and same(row, known):  # (a row is never added twice)
                        group.append(row)
                        waiting.append(row)
        found |= {row.id for row in group}
    return found
