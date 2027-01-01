"""Proposed changes to preferences.yaml from the conversation, applied only on Accept (CH-159).

The model may suggest one small change (an excluded title word, company, or location, or turning a
work mode on or off). A suggestion becomes a pending `Proposal` with a readable before/after diff.
Nothing changes until the user presses Accept; Accept validates the result, saves a backup copy of
the old file next to it, and writes only `preferences.yaml` in the data folder. A change the user
declined is not proposed again for `proposal_repeat_days`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.files import free_backup_name, write_private
from careerhub.core.localtime import local_time
from careerhub.core.models import Proposal, utcnow
from careerhub.core.names import company_key
from careerhub.core.settings import load_settings
from careerhub.core.yamlfile import edit_yaml_text
from careerhub.modules.jobs.find_boards import BOARD_URLS
from careerhub.modules.jobs.places import parse_place, place_key, state_code
from careerhub.modules.jobs.several import looks_like_several
from careerhub.profile.files import (
    ProfileFileError,
    parse_yaml,
    preferences_path,
    read_profile_text,
)
from careerhub.profile.models import Preferences

KIND = "preference_change"
SOURCE_KIND = "source_proposal"
RUBRIC_KIND = "rubric_change"
#: The kinds the conversation panel lists, accepts and rejects.
PANEL_KINDS = (KIND, SOURCE_KIND, RUBRIC_KIND)
LIST_KEYS = ("excluded_title_words", "excluded_companies", "locations")
MODE_KEYS = ("remote_ok", "hybrid_ok", "onsite_ok")
MAX_VALUE_CHARS = 100
_TOKEN = re.compile(r"^[a-z0-9-]{2,60}$")


class ProposalError(Exception):
    """The proposal can't be made or applied; the message says why in plain words."""


class PreferenceChange(BaseModel):
    """One small change to the user's hard constraints."""

    model_config = ConfigDict(extra="ignore")

    key: Literal[
        "excluded_title_words",
        "excluded_companies",
        "locations",
        "remote_ok",
        "hybrid_ok",
        "onsite_ok",
    ]
    action: Literal["add", "remove", "set"]
    value: str | bool

    @model_validator(mode="after")
    def _consistent(self) -> PreferenceChange:
        if self.key in LIST_KEYS:
            if self.action == "set" or not isinstance(self.value, str):
                raise ValueError("a list setting is changed with add or remove and a text value")
            self.value = " ".join(self.value.split())
            if not self.value or len(self.value) > MAX_VALUE_CHARS:
                raise ValueError("the value must be 1 to 100 characters")
            return self
        if self.value in ("true", "false"):  # written as a text by the model
            self.value = self.value == "true"
        if self.action != "set" or not isinstance(self.value, bool):
            raise ValueError("a work mode is changed with set and true or false")
        return self

    def title(self) -> str:
        """Describe the change in a sentence."""
        if self.key in LIST_KEYS:
            word = "Add" if self.action == "add" else "Remove"
            where = "to" if self.action == "add" else "from"
            return f"{word} {self.value!r} {where} {self.key.replace('_', ' ')}"
        return f"Turn {self.key.removesuffix('_ok')} jobs {'on' if self.value else 'off'}"


class SourceChange(BaseModel):
    """One company job board the person asked to follow."""

    #: An address of its own is refused: the address is built here, from the checked name.
    model_config = ConfigDict(extra="forbid")

    kind: Literal["greenhouse", "lever", "ashby"]
    company: str = Field(min_length=1, max_length=100)
    token: str

    @field_validator("company")
    @classmethod
    def _tidy_company(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("the company needs a name")
        return value

    @field_validator("token")
    @classmethod
    def _check_token(cls, value: str) -> str:
        value = value.strip().lower()
        if not _TOKEN.match(value):
            raise ValueError("the board name must be 2 to 60 letters, digits or dashes")
        return value

    def url(self) -> str:
        """Return the board's public address, built from the checked name."""
        return BOARD_URLS[self.kind].format(token=self.token)

    def title(self) -> str:
        """Describe the suggestion in a sentence."""
        return f"Follow {self.company} jobs ({self.kind} board {self.token!r})"


class RubricChange(BaseModel):
    """One change to the scoring rubric: add, remove, reweigh or reword a criterion."""

    model_config = ConfigDict(extra="ignore")

    action: Literal["add", "remove", "reweigh", "reword"]
    name: str = Field(min_length=1, max_length=60)
    weight: float | None = Field(default=None, gt=0, le=100)
    description: str | None = Field(default=None, min_length=1, max_length=400)

    @field_validator("weight", "description", mode="before")
    @classmethod
    def _blank_is_none(cls, value: object) -> object:
        """Read "" as not given: a model fills in every key of the form it was shown."""
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def _consistent(self) -> RubricChange:
        self.name = " ".join(self.name.split())
        if self.description is not None:
            self.description = " ".join(self.description.split())
        needs = {
            "add": (True, True),
            "remove": (False, False),
            "reweigh": (True, False),
            "reword": (False, True),
        }[self.action]
        if (self.weight is not None, self.description is not None) != needs or not self.name:
            raise ValueError(f"{self.action} needs exactly the fields it changes")
        return self

    def title(self) -> str:
        """Describe the change in a sentence."""
        verbs = {
            "add": "Add",
            "remove": "Remove",
            "reweigh": "Change the weight of",
            "reword": "Reword",
        }
        return f"{verbs[self.action]} the rubric criterion {self.name!r}"


def _says_nothing(value: Any) -> bool:
    """Say whether a model wrote "no suggestion" in its own way: null, "none", {}, a blank form."""
    if isinstance(value, dict):
        return all(_says_nothing(item) for item in value.values())
    return not value or str(value).strip().lower() in ("null", "none")


class ConversationProposal(BaseModel):
    """What the model may attach to an answer (the schema the conversation prompt asks for)."""

    model_config = ConfigDict(extra="ignore")

    answer: str = Field(min_length=1, max_length=6000)  # cut to 1,500 for display
    change: PreferenceChange | None = None
    source: SourceChange | None = None
    rubric: RubricChange | None = None
    #: True when a suggestion came with the answer but could not be read (never set by the model).
    dropped: bool = False

    @model_validator(mode="before")
    @classmethod
    def _drop_a_bad_suggestion(cls, data: Any) -> Any:
        """Keep the answer when the attached suggestion is malformed; only the suggestion goes."""
        if not isinstance(data, dict):
            return data
        models: dict[str, type[BaseModel]] = {
            "change": PreferenceChange,
            "source": SourceChange,
            "rubric": RubricChange,
        }
        kept, dropped = dict(data), False
        for name, model in models.items():
            value, kept[name] = data.get(name), None
            if _says_nothing(value):
                continue
            try:
                kept[name] = model.model_validate(value)
            except ValidationError:
                dropped = True
        return {**kept, "dropped": dropped}


def _current() -> dict[str, Any]:
    path = preferences_path()
    if not path.exists():
        return {}
    return parse_yaml(read_profile_text(path), path.name)


def _value(data: dict[str, Any], key: str) -> Any:
    """Return the current value of a hard-constraint key (a missing key means its default)."""
    default: Any = [] if key in LIST_KEYS else True
    hard = data.get("hard_constraints")
    if isinstance(hard, dict) and hard.get(key) is not None:
        return hard[key]
    return default


def apply_change(data: dict[str, Any], change: PreferenceChange) -> dict[str, Any]:
    """Return a copy of the preferences dict with `change` applied (no file is touched)."""
    new: dict[str, Any] = json.loads(json.dumps(data, default=str))
    if new.get("hard_constraints") is None:  # also the heading with nothing under it
        new["hard_constraints"] = {}
    hard = new["hard_constraints"]
    if not isinstance(hard, dict):
        raise ProposalError("hard_constraints in preferences.yaml is not a set of named values.")
    if change.key in LIST_KEYS:
        current = hard.get(change.key) or []
        if not isinstance(current, list):  # "locations: Boston" would be taken letter by letter
            raise ProposalError(
                f"{change.key} in preferences.yaml is not a list, so it was not changed. Put its "
                "value in square brackets first."
            )
        items = [str(x) for x in current]
        wanted = str(change.value).casefold()
        if change.action == "add" and wanted not in {x.casefold() for x in items}:
            items.append(str(change.value))
        if change.action == "remove":
            items = [x for x in items if x.casefold() != wanted]
        hard[change.key] = items
    else:
        hard[change.key] = change.value
    return new


def _show(value: Any) -> str:
    return (
        yaml.safe_dump(value, default_flow_style=True, allow_unicode=True)
        .strip()
        .removesuffix("...")
        .strip()
    )


def render_diff(old: dict[str, Any], new: dict[str, Any], key: str) -> str:
    """Show the one key that changes, before and after, in plain lines."""
    before: Any = (old.get("hard_constraints") or {}).get(key, [] if key in LIST_KEYS else True)
    after = (new.get("hard_constraints") or {}).get(key)
    diff = f"hard_constraints.{key}\n- {_show(before)}\n+ {_show(after)}"
    if key == "locations" and bool(before) != bool(after):
        now = "Only jobs in these places are shown" if after else "Jobs anywhere are shown"
        diff += f"\n{now} from then on."
    return diff


def _known_as(data: dict[str, Any], change: PreferenceChange) -> PreferenceChange:
    """Name the item to remove as it is in the file: "Boston" means "Boston, MA" (CH-338).

    The model doesn't see the list, so it can't know. Raises `ProposalError` when several fit.
    """
    items = _value(data, change.key)
    if change.action != "remove" or not isinstance(items, list):
        return change
    wanted = str(change.value)
    if wanted.casefold() in {str(item).casefold() for item in items}:
        return change
    alike = [str(item) for item in items if _alike(change.key, str(item), wanted)]
    if len(alike) > 1:
        raise ProposalError(f"several entries fit; say which one: {'; '.join(alike)}.")
    return change.model_copy(update={"value": alike[0]}) if alike else change


#: Short names of cities, to find "New York, NY" when "NYC" is asked for.
_SHORT_CITIES = {
    "nyc": "new york", "new york city": "new york", "sf": "san francisco", "la": "los angeles",
    "dc": "washington", "washington dc": "washington",
}  # fmt: skip


def _alike(key: str, saved: str, wanted: str) -> bool:
    """Say whether two texts name one company, or one place as far as both say."""
    if key == "excluded_companies":
        return company_key(saved) == company_key(wanted)
    if key != "locations":
        return False
    one, two = parse_place(saved), parse_place(wanted)
    cities = [place_key(place.city or place.text) for place in (one, two)]
    if _SHORT_CITIES.get(cities[0], cities[0]) != _SHORT_CITIES.get(cities[1], cities[1]):
        return False
    regions = [state_code(place.region) or place.region for place in (one, two)]
    # "Portland, ME" is not the "Portland, OR" on the list.
    return None in regions or regions[0] == regions[1]


def _check_one(change: PreferenceChange) -> None:
    """Raise `ProposalError` if one item to add holds several places or companies."""
    if change.action == "add" and looks_like_several(change.key, str(change.value)):
        raise ProposalError(
            "that looks like several. Ask for one at a time, or add it on the Profile page if it "
            "is one."
        )


def _check_modes(new: dict[str, Any], change: PreferenceChange) -> None:
    """Raise `ProposalError` if no way of working is left on: every job would be hidden."""
    if change.key in MODE_KEYS and not any(_value(new, key) for key in MODE_KEYS):
        raise ProposalError("it would turn off the last way of working, and so hide every job.")


def _meaning(kind: str, body: str | None) -> object:
    """Return what a suggestion changes, so that its spelling doesn't matter (CH-289).

    "Sales" is "sales", and a board is its address, whatever the model calls the company.
    """
    try:
        data = json.loads(body or "{}")
    except ValueError:
        return body
    if not isinstance(data, dict):
        return body
    if kind == SOURCE_KIND:
        data.pop("company", None)
    return {k: v.casefold() if isinstance(v, str) else v for k, v in data.items()}


def _same(session: Session, kind: str, body: str | None, status: str) -> list[Proposal]:
    """Return the suggestions with this status that would change the same thing."""
    wanted = _meaning(kind, body)
    found = session.scalars(
        select(Proposal)
        .where(Proposal.kind == kind, Proposal.status == status)
        .order_by(Proposal.id)
    )
    return [p for p in found if _meaning(kind, p.body) == wanted]


def declined_recently(session: Session, kind: str, body: str, now: datetime) -> bool:
    """Say whether the user declined the same change within `proposal_repeat_days`."""
    window = timedelta(days=load_settings().proposal_repeat_days)
    return any(
        p.decided_at is not None and now - p.decided_at < window
        for p in _same(session, kind, body, "rejected")
    )


def same_pending(session: Session, kind: str, body: str | None) -> Proposal | None:
    """Return the suggestion of the same change that already waits for the user, if any."""
    return next(iter(_same(session, kind, body, "pending")), None)


def _diff_now(proposal: Proposal) -> str | None:
    """Return the before/after of a suggestion against today's file.

    Raises `ProposalError` when the change is pointless or impossible now.
    """
    if proposal.kind == SOURCE_KIND:
        return proposal.diff
    if proposal.kind == RUBRIC_KIND:
        from careerhub.modules.rubric_proposals import rubric_diff_now

        return rubric_diff_now(proposal)
    try:
        change = PreferenceChange.model_validate_json(proposal.body or "{}")
        current = _current()
    except (ValidationError, ProfileFileError):
        raise ProposalError("preferences.yaml or that suggestion has a problem.") from None
    new = apply_change(current, change)
    if _value(new, change.key) == _value(current, change.key):
        raise ProposalError("Your preferences already say that.")
    return render_diff(current, new, change.key)


def propose(session: Session, change: PreferenceChange, now: datetime | None = None) -> Proposal:
    """Save a pending proposal for `change`, with its diff. Raises `ProposalError` if pointless."""
    now = now or utcnow()
    _check_one(change)
    current = _current()
    change = _known_as(current, change)
    new = apply_change(current, change)
    if _value(new, change.key) == _value(current, change.key):
        raise ProposalError("Your preferences already say that.")
    _check_modes(new, change)
    try:
        Preferences.model_validate(new)
    except ValidationError:
        raise ProposalError("That change would make preferences.yaml invalid.") from None
    body = change.model_dump_json()
    if declined_recently(session, KIND, body, now):
        raise ProposalError("You declined that change recently, so it is not suggested again yet.")
    pending = same_pending(session, KIND, body)
    if pending is not None:
        # The file may have changed since; an out-of-date before/after could never be accepted
        # (CH-269).
        pending.body, pending.title = body, change.title()  # it may be spelled differently now
        pending.diff = render_diff(current, new, change.key)
        session.commit()
        return pending
    proposal = Proposal(
        kind=KIND,
        title=change.title(),
        body=body,
        origin="conversation",
        target="preferences",
        diff=render_diff(current, new, change.key),
    )
    session.add(proposal)
    session.commit()
    return proposal


def pending_proposals(session: Session) -> list[Proposal]:
    """Return the conversation's proposals waiting for the user, oldest first."""
    return list(
        session.scalars(
            select(Proposal)
            .where(Proposal.kind.in_(PANEL_KINDS), Proposal.status == "pending")
            .order_by(Proposal.id)
        )
    )


def _pending(session: Session, proposal_id: int) -> Proposal:
    proposal = session.get(Proposal, proposal_id)
    if proposal is None or proposal.kind not in PANEL_KINDS or proposal.status != "pending":
        raise ProposalError("That suggestion is no longer waiting for a decision.")
    return proposal


def scores_again(proposal: Proposal) -> bool:
    """Say whether accepting a preference change makes the next run score jobs again.

    Places and work modes are part of what jobs are scored on; excluded words and companies aren't.
    A rubric change says so in its own before/after.
    """
    if proposal.kind in (SOURCE_KIND, RUBRIC_KIND):
        return False
    key = str(json.loads(proposal.body or "{}").get("key", ""))
    return key == "locations" or key.endswith("_ok")


def diff_mark(proposal: Proposal) -> str:
    """Return a short mark of the before/after a page shows, to send back with Accept."""
    return hashlib.sha256((proposal.diff or "").encode()).hexdigest()[:16]


def accept(
    session: Session, proposal_id: int, now: datetime | None = None, seen: str | None = None
) -> Proposal:
    """Apply a pending proposal to preferences.yaml (keeping a backup copy), mark it accepted.

    The change is applied only if the file still shows the same before/after the user saw. `seen` is
    the `diff_mark` of the page the press came from: an older page, or the second press of a double
    click, must not accept a before/after that was worked out since (CH-365).
    """
    proposal = _pending(session, proposal_id)
    if seen is not None and seen != diff_mark(proposal):
        raise ProposalError(
            "This suggestion has changed since that page was opened. "
            "Check it below and press Accept again."
        )
    when = now or utcnow()
    if proposal.kind == SOURCE_KIND:
        from careerhub.modules.source_proposals import accept_source

        return accept_source(session, proposal, when)
    if proposal.kind == RUBRIC_KIND:
        from careerhub.modules.rubric_proposals import accept_rubric

        return accept_rubric(session, proposal, when)
    change = PreferenceChange.model_validate_json(proposal.body or "{}")
    try:
        current = _current()
        new = apply_change(current, change)
        Preferences.model_validate(new)
    except (ProfileFileError, ValidationError, ProposalError):
        raise ProposalError(
            "preferences.yaml has changed or has a problem, so the change was not applied."
        ) from None
    _check_one(change)  # also one that waited since before this was checked
    _check_modes(new, change)
    if render_diff(current, new, change.key) != proposal.diff:
        proposal.diff = render_diff(current, new, change.key)
        session.commit()
        raise ProposalError(
            "Your preferences changed since this was suggested, so it was not applied. "
            "It now shows the current before and after: check it and press Accept again."
        )
    path = preferences_path()
    original_text = path.read_text(encoding="utf-8") if path.exists() else None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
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
        raise ProposalError(
            "preferences.yaml could not be written, so nothing was changed."
        ) from None
    return proposal


def reject(session: Session, proposal_id: int, now: datetime | None = None) -> Proposal:
    """Mark a pending proposal rejected; the file is not touched."""
    proposal = _pending(session, proposal_id)
    proposal.status = "rejected"
    proposal.decided_at = now or utcnow()
    session.commit()
    return proposal


def declined_proposals(session: Session, now: datetime | None = None) -> list[Proposal]:
    """Return suggestions declined within `declined_keep_days`, newest first (they can be reopened).

    Older ones are not deleted; they just stop being listed. The rule that the same suggestion is
    not made again (`proposal_repeat_days`) is unchanged.
    """
    since = (now or utcnow()) - timedelta(days=load_settings().declined_keep_days)
    return list(
        session.scalars(
            select(Proposal)
            .where(
                Proposal.kind.in_(PANEL_KINDS),
                Proposal.status == "rejected",
                Proposal.decided_at.is_not(None),
                Proposal.decided_at >= since,
            )
            .order_by(Proposal.decided_at.desc(), Proposal.id.desc())
        )
    )


def reopen(session: Session, proposal_id: int, now: datetime | None = None) -> Proposal:
    """Put a declined suggestion back among the pending ones (nothing is applied)."""
    proposal = session.get(Proposal, proposal_id)
    if proposal is None or proposal.kind not in PANEL_KINDS or proposal.status != "rejected":
        raise ProposalError("That suggestion is not on the Declined list.")
    if proposal not in declined_proposals(session, now):
        raise ProposalError("That suggestion was declined too long ago to reopen. Ask again.")
    if same_pending(session, proposal.kind, proposal.body) is not None:
        raise ProposalError("The same suggestion is already waiting for you.")
    proposal.diff = _diff_now(proposal)  # the file may have changed since it was declined (CH-289)
    proposal.status = "pending"
    proposal.decided_at = None
    session.commit()
    return proposal
