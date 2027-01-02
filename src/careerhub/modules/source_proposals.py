"""Suggested job sources from the conversation, saved as proposals (CH-161).

The model may suggest one company job board (Greenhouse, Lever or Ashby) when the person asks to
follow a company. Accepting the suggestion only saves it as a *proposed* source; the existing
source approval (`hub sources approve`) still decides, and nothing is fetched until then. The
address is built here from a checked board name, never taken from the model.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from careerhub.core.models import Proposal, Source, utcnow
from careerhub.modules.jobs.sources import approval_note, propose_source
from careerhub.modules.proposals import (
    SOURCE_KIND,
    ProposalError,
    SourceChange,
    declined_recently,
    same_pending,
)


def _existing(session: Session, change: SourceChange) -> Source | None:
    """Return the saved source for this board, ignoring upper/lower case in its address."""
    return session.scalars(
        select(Source).where(func.lower(Source.url) == change.url().lower())
    ).first()


def propose_source_change(
    session: Session, change: SourceChange, now: datetime | None = None
) -> Proposal:
    """Save a pending proposal to add `change`'s board. Raises `ProposalError` if pointless."""
    now = now or utcnow()
    known = _existing(session, change)
    if known is not None and known.status == "approved":
        raise ProposalError("That job board is already in your sources.")
    if known is not None:  # nothing is fetched from it (CH-359)
        note = approval_note(session, known.url)
        raise ProposalError(f"That job board is already in your sources, but not in use: {note}.")
    body = change.model_dump_json()
    if declined_recently(session, SOURCE_KIND, body, now):
        raise ProposalError("You declined that source recently, so it is not suggested again yet.")
    pending = same_pending(session, SOURCE_KIND, body)
    if pending is not None:
        return pending
    proposal = Proposal(
        kind=SOURCE_KIND,
        title=change.title(),
        body=body,
        origin="conversation",
        target="source_list",
        diff=f"+ source: {change.company}\n+ address: {change.url()}\n"
        "Accepting only saves it as a proposed source. Nothing is fetched until you approve it.",
    )
    session.add(proposal)
    session.commit()
    return proposal


def accept_source(session: Session, proposal: Proposal, when: datetime) -> Proposal:
    """Save the board as a proposed source (the user approves it separately) and mark accepted."""
    try:
        change = SourceChange.model_validate_json(proposal.body or "{}")
    except ValueError:
        raise ProposalError("That suggestion is damaged, so it was not applied.") from None
    if _existing(session, change) is None:
        propose_source(session, change.kind, change.company, change.url(), {"board": change.token})
    proposal.status = "accepted"
    proposal.decided_at = when
    session.commit()
    return proposal
