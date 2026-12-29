"""Decide whether the profile is ready for scoring (CH-102).

While the profile is still being built, scores would change every night and cost money for nothing.
Scoring and tailoring stay off until the user runs `hub profile ready`, which first checks this
list. Accepted resume facts count toward skills and education. The switch is a small file in the
data folder (`profile/ready.json`) holding the date; `hub profile ready --off` removes it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from sqlalchemy.orm import Session

from careerhub.core.files import write_private
from careerhub.core.paths import data_dir
from careerhub.profile.documents import read_document
from careerhub.profile.eligibility import parse_graduation
from careerhub.profile.facts import accepted_facts
from careerhub.profile.files import ProfileFileError, load_preferences, load_profile_doc
from careerhub.profile.inputs import find_resume
from careerhub.profile.rubric import load_rubric

READY_FILENAME = "ready.json"
DEFAULT_MIN_SKILLS = 1


@dataclass(frozen=True)
class Readiness:
    """Whether scoring is switched on, and what is still missing from the profile."""

    on: bool
    since: date | None = None
    missing: list[str] = field(default_factory=list)


def ready_path() -> Path:
    """Return where the switch is stored (it may not exist)."""
    return data_dir() / "profile" / READY_FILENAME


def scoring_since() -> date | None:
    """Return the date scoring was switched on, or None if it is off."""
    path = ready_path()
    try:
        return date.fromisoformat(json.loads(path.read_text(encoding="utf-8"))["since"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def set_scoring(on: bool, today: date) -> None:
    """Switch scoring on (stamped with `today`) or off."""
    path = ready_path()
    if on:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_private(path, json.dumps({"since": today.isoformat()}) + "\n")
    else:
        path.unlink(missing_ok=True)


#: The name in the starter `docs/examples/profile.md`.
def missing_items(session: Session | None, min_skills: int = DEFAULT_MIN_SKILLS) -> list[str]:
    """List what the profile still lacks (empty when it is ready). Never reads document text out."""
    missing: list[str] = []
    try:
        doc, preferences = load_profile_doc(), load_preferences()
    except ProfileFileError:
        return ["profile.md or preferences.yaml has a problem (run hub profile show)"]
    facts = accepted_facts(session) if session is not None else None
    if doc is None:
        return [
            "profile.md is missing: press Edit beside About you on the Profile page, so Career Hub "
            "knows who you are"
        ]
    if not doc.has_real_name:
        missing.append(
            "Name: put your own name in profile.md (name: at the top), so it can be removed "
            "from your resume before a model sees it"
        )
    skills = {s.strip().lower() for s in doc.skills if s.strip()}
    if facts:
        skills |= {s.strip().lower() for s in facts.skills if s.strip()}
    has_graduation = any(e.graduation for e in doc.education) or any(
        parse_graduation(e.graduation) for e in (facts.education if facts else [])
    )
    if not has_graduation:
        missing.append(
            "Education: add your school and expected graduation date to profile.md, or accept "
            "the education read from your resume with `hub profile facts accept`; "
            "filters and scoring use your graduation window"
        )
    if len(skills) < min_skills:
        missing.append(
            f"Skills: {len(skills)} of {min_skills} needed. Scoring uses your skills as a rough "
            f"guide, so list at least {min_skills}. Add them under skills: in profile.md, or "
            "accept the skills read from your resume with `hub profile facts accept`. Both places "
            "count and a skill listed twice counts once. The number is the profile_min_skills "
            "setting (0 turns this check off)"
        )
    if not (doc.interests or doc.about.strip()):
        missing.append(
            "Interests: add interests: or a few lines under About in profile.md, so scoring "
            "knows what you want to do"
        )
    resume, why = find_resume()
    document = read_document(resume.main) if resume else None
    if document is None or not document.text.strip():
        reason = why or " ".join(document.problems if document else ()) or "It holds no text."
        missing.append(
            f"Resume: put a resume Career Hub can read in inputs/resume. {reason.rstrip('.')}"
        )
    if preferences is None:  # no places in it means anywhere, as the rules form says (CH-320)
        missing.append(
            "Your rules: preferences.yaml is missing. Press Edit beside your rules on the Profile "
            "page and say where you would work"
        )
    try:
        has_rubric = load_rubric() is not None
    except ProfileFileError as error:  # one typo must not take the pages down (CH-286)
        missing.append(f"Rubric: {error}")
    else:
        if not has_rubric:
            missing.append(
                "Rubric: rubric.yaml is missing. It lists what makes a job a good fit, and scoring "
                "needs it. Press Use the starter criteria on the Profile page"
            )
    return missing


def current_readiness(session: Session | None, min_skills: int = DEFAULT_MIN_SKILLS) -> Readiness:
    """Return the switch and, while it is off, what is missing."""
    since = scoring_since()
    if since is not None:
        return Readiness(True, since, [])
    return Readiness(False, None, missing_items(session, min_skills))
