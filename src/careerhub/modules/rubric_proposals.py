"""Suggested rubric changes from the conversation, applied only on Accept (CH-160).

The model may suggest adding, removing, reweighing or rewording one criterion. A suggestion becomes
a pending `Proposal` with a before/after diff. Accept validates the result, saves a backup of
`rubric.yaml` next to it, and writes it with `version` + 1. Scores are tied to the rubric version,
so the next nightly run re-scores the jobs. Nothing else is touched.
"""

from __future__ import annotations

import difflib
import os
from datetime import datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from careerhub.core.files import free_backup_name, write_private
from careerhub.core.localtime import local_time
from careerhub.core.models import Proposal, utcnow
from careerhub.core.yamlfile import edit_yaml_text
from careerhub.modules.proposals import (
    RUBRIC_KIND,
    ProposalError,
    RubricChange,
    declined_recently,
    same_pending,
)
from careerhub.profile.files import ProfileFileError, parse_yaml, read_profile_text
from careerhub.profile.rubric import Rubric, criterion_key, rubric_path

ALREADY = "Your rubric already says that, so there is nothing to change."


def _current() -> dict[str, Any]:
    path = rubric_path()
    if not path.exists():
        raise ProposalError("There is no rubric yet, so there is nothing to change.")
    return parse_yaml(read_profile_text(path), path.name)


def _criteria(data: dict[str, Any]) -> list[dict[str, Any]]:
    items = data.get("criteria")
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ProposalError("rubric.yaml has a problem, so it was not changed.")
    return [dict(i) for i in items]


def apply_rubric_change(data: dict[str, Any], change: RubricChange) -> dict[str, Any]:
    """Return a copy of the rubric dict with `change` applied and the version raised by one."""
    criteria = _criteria(data)
    wanted = change.name.casefold()
    index = next(
        (i for i, c in enumerate(criteria) if str(c.get("name", "")).casefold() == wanted), None
    )
    if change.action == "add":
        if index is not None:
            raise ProposalError(f"The rubric already has a criterion called {change.name!r}.")
        criteria.append(
            {"name": change.name, "weight": change.weight, "description": change.description}
        )
    else:
        if index is None:
            raise ProposalError(f"The rubric has no criterion called {change.name!r}.")
        if change.action == "remove":
            del criteria[index]
        elif change.action == "reweigh":
            criteria[index]["weight"] = change.weight
        else:
            criteria[index]["description"] = change.description
    try:
        version = Rubric.model_validate(data).version  # reads "3" as 3, like the loader does
    except ValidationError:
        raise ProposalError("rubric.yaml has a problem, so it was not changed.") from None
    return {**data, "version": version + 1, "criteria": criteria}


def _as_in_the_rubric(data: dict[str, Any], change: RubricChange) -> RubricChange:
    """Return `change` with the rubric's own name for the criterion it is about (CH-367).

    The prompt shows "pay (weight 2)", and a model may copy that, as it may when scoring. Two names
    that only differ in signs ("C" and "C++") are never guessed between.
    """
    names = [str(item.get("name", "")) for item in _criteria(data)]
    if change.action == "add" or change.name.casefold() in map(str.casefold, names):
        return change
    meant = [name for name in names if criterion_key(name) == criterion_key(change.name)]
    return change.model_copy(update={"name": meant[0]}) if len(meant) == 1 else change


def _line(criterion: dict[str, Any]) -> str:
    weight = criterion.get("weight")
    shown = f"{weight:g}" if isinstance(weight, int | float) else str(weight)
    return f"{criterion.get('name')}: weight {shown}, {criterion.get('description')}"


def render_rubric_diff(old: dict[str, Any], new: dict[str, Any], name: str) -> str:
    """Show the whole rubric before and after: unchanged criteria plain, the change as -/+ lines.

    Showing every criterion means Accept can refuse if anything in the file differs from what the
    user was shown (not only the criterion being changed). `name` is kept for callers' symmetry.
    """
    before = [_line(c) for c in _criteria(old)]
    after = [_line(c) for c in _criteria(new)]
    body = [line for line in difflib.ndiff(before, after) if not line.startswith("? ")]
    return "\n".join(
        [
            f"rubric.yaml version {old.get('version')} -> {new.get('version')}",
            *body,
            "Jobs are scored again on the next nightly run.",
            "Saving keeps your comments and layout, and a copy of the old file is kept.",
        ]
    )


def _check(old: dict[str, Any], new: dict[str, Any]) -> None:
    if _criteria(old) == _criteria(new):  # a new version alone would score every job again
        raise ProposalError(ALREADY)
    try:
        Rubric.model_validate(new)
    except ValidationError:
        raise ProposalError("That change would make rubric.yaml invalid.") from None


def propose_rubric_change(
    session: Session, change: RubricChange, now: datetime | None = None
) -> Proposal:
    """Save a pending proposal for `change`, with its diff. Raises `ProposalError` if pointless."""
    now = now or utcnow()
    try:
        current = _current()
        change = _as_in_the_rubric(current, change)
        new = apply_rubric_change(current, change)
        _check(current, new)
        diff = render_rubric_diff(current, new, change.name)
    except ProfileFileError as problem:
        raise ProposalError(str(problem)) from None
    body = change.model_dump_json()
    if declined_recently(session, RUBRIC_KIND, body, now):
        raise ProposalError("You declined that change recently, so it is not suggested again yet.")
    pending = same_pending(session, RUBRIC_KIND, body)
    if pending is not None:
        # The file may have changed since; an out-of-date before/after could never be accepted
        # (CH-269).
        pending.body, pending.title = body, change.title()  # it may be spelled differently now
        pending.diff = diff
        session.commit()
        return pending
    proposal = Proposal(
        kind=RUBRIC_KIND,
        title=change.title(),
        body=body,
        origin="conversation",
        target="rubric",
        diff=diff,
    )
    session.add(proposal)
    session.commit()
    return proposal


def rubric_diff_now(proposal: Proposal) -> str:
    """Return a suggestion's before/after against today's rubric, or raise `ProposalError`."""
    try:
        change = RubricChange.model_validate_json(proposal.body or "{}")
        current = _current()
        new = apply_rubric_change(current, change)
        _check(current, new)
        return render_rubric_diff(current, new, change.name)
    except (ProfileFileError, ValidationError):
        raise ProposalError("rubric.yaml or that suggestion has a problem.") from None


def accept_rubric(session: Session, proposal: Proposal, when: datetime) -> Proposal:
    """Write the changed rubric (version + 1) with a backup of the old file; mark accepted."""
    try:
        change = RubricChange.model_validate_json(proposal.body or "{}")
        current = _current()
        new = apply_rubric_change(current, change)
        _check(current, new)
        diff = render_rubric_diff(current, new, change.name)
    except (ProfileFileError, ProposalError, ValueError) as problem:
        if str(problem) == ALREADY:
            raise ProposalError(ALREADY) from None
        raise ProposalError(
            "rubric.yaml has changed or has a problem, so the change was not applied."
        ) from None
    if diff != proposal.diff:
        proposal.diff = diff
        session.commit()
        raise ProposalError(
            "Your rubric changed since this was suggested, so it was not applied. "
            "It now shows the current before and after: check it and press Accept again."
        )
    path = rubric_path()
    original_text = path.read_text(encoding="utf-8")
    try:
        backup = free_backup_name(path, local_time(when))
        with open(backup, "x", encoding="utf-8") as handle:
            os.chmod(backup, 0o600)
            handle.write(path.read_text(encoding="utf-8"))
        proposal.status = "accepted"
        proposal.decided_at = when
        session.flush()
        write_private(path, edit_yaml_text(original_text, new))
        session.commit()
    except OSError:
        session.rollback()
        raise ProposalError("rubric.yaml could not be written, so nothing was changed.") from None
    return proposal
