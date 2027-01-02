"""Score a job against the rubric and save the result (build step 6).

The model rates each rubric criterion 0 to 10 and writes an explanation; the **code** combines the
ratings into the fit score (a weighted average scaled to 0-100), so the arithmetic is never the
model's job. Calls are tier PERSONAL (the prompt contains the user's profile, without their name),
so they only reach providers the privacy rules allow. Each saved score records the model, prompt
version, and rubric version, and a job already scored with the same versions is skipped.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.localtime import user_day
from careerhub.core.models import Assessment, Job, utcnow
from careerhub.core.settings import Settings, SettingsError, load_settings
from careerhub.llm import LLMRequest, PrivacyTier, Router
from careerhub.llm.lenient import LenientAnswer
from careerhub.llm.validated import complete_validated_detailed
from careerhub.modules.jobs.age import age_days, days_left, deadline_passed, posting_date
from careerhub.modules.jobs.believable import believable_facts, states_year
from careerhub.modules.jobs.extract import fitted
from careerhub.modules.jobs.store import only_visible_copies
from careerhub.modules.jobs.tries import limited_tries
from careerhub.profile.changes import build_snapshot
from careerhub.profile.contact_names import contact_remover, request_without_contacts
from careerhub.profile.eligibility import has_graduated
from careerhub.profile.extract import ProfileFacts
from careerhub.profile.facts import accepted_facts, facts_text
from careerhub.profile.files import ProfileFileError, load_preferences
from careerhub.profile.models import Preferences, ProfileDoc
from careerhub.profile.redact import Hide, personal_text
from careerhub.profile.rubric import Rubric, criterion_key
from careerhub.prompts import load_prompt, render

PROMPT_NAME = "score_job"
PROMPT_VERSION = 3
MAX_POSTING_CHARS = 6_000


class ScoringError(ValueError):
    """The model's answer didn't cover the rubric correctly. The message has no model text."""

    safe_message = True


class CriterionScore(LenientAnswer):
    """The model's rating of one criterion."""

    name: str
    score: int = Field(ge=0, le=10)
    reason: str = ""

    @field_validator("score", mode="before")
    @classmethod
    def _round_half_points(cls, value: object) -> object:
        """Round 7.5 to 8: a half point is no reason to lose the job's score (CH-230)."""
        return int(value + 0.5) if isinstance(value, float) and 0 <= value <= 10 else value


class ScoreAnswer(BaseModel):
    """What the model must return."""

    model_config = ConfigDict(extra="ignore")

    criteria: list[CriterionScore]
    explanation: str = Field(min_length=1, max_length=1500)

    @field_validator("explanation", mode="before")
    @classmethod
    def _shorten(cls, value: object) -> object:
        """Cut a long explanation instead of losing the score (CH-230)."""
        return value[:1499] + "\u2026" if isinstance(value, str) and len(value) > 1500 else value


def profile_text(
    doc: ProfileDoc, facts: ProfileFacts | None = None, hide: Hide | None = None
) -> str:
    """Describe the person for the prompt, with contact details, name, and aliases removed.

    The name is never listed, and anything the user wrote in `about` goes through `personal_text`,
    so a link, email, phone number, or the name itself can't reach a cloud model. `facts` are the
    user's accepted resume and transcript facts (never pending ones); `profile.md` wins over them.
    `hide` removes contacts, for a prompt.
    """
    lines = [f"Education: {e.degree}, {e.school}" for e in doc.education]
    lines.append(f"Skills: {', '.join(doc.skills) or 'not listed'}")
    lines.append(f"Interests: {', '.join(doc.interests) or 'not listed'}")
    if doc.about:  # redact before cutting, so a cut can't leave half an email behind
        lines.append(f"About: {personal_text(doc.about, doc.name, doc.aliases, hide)[:1500]}")
    if facts is not None:
        lines.append(facts_text(facts, doc))
    return personal_text("\n".join(lines), doc.name, doc.aliases, hide)


def safe_rubric(
    rubric: Rubric, name: str = "", aliases: Sequence[str] = (), hide: Hide | None = None
) -> Rubric:
    """Return `rubric` with each criterion's name and description made safe for a cloud model.

    The user writes rubric.yaml by hand, so it goes through `personal_text` like the profile: a
    name, email, phone number, or link typed into a criterion can't reach a model. The same safe
    copy is used to check the model's answer, so a redacted name still matches (CH-133).
    """
    criteria = [
        c.model_copy(
            update={
                "name": personal_text(c.name, name, aliases, hide) or c.name,
                "description": personal_text(c.description, name, aliases, hide),
            }
        )
        for c in rubric.criteria
    ]
    return rubric.model_copy(update={"criteria": criteria})


def rubric_text(rubric: Rubric, name: str = "", aliases: Sequence[str] = ()) -> str:
    """List the criteria with their weights and descriptions, as safe for a cloud model."""
    return "\n".join(
        f"- {c.name} (weight {c.weight:g}): {c.description}"
        for c in safe_rubric(rubric, name, aliases).criteria
    )


def combine(rubric: Rubric, answer: ScoreAnswer) -> float:
    """Return the weighted fit score, 0 to 100.

    Raises `ScoringError` unless every criterion is scored exactly once.
    """
    names = [c.name for c in rubric.criteria]
    alike = len({criterion_key(name) for name in names}) < len(names)  # "C" and "C++"

    def key_of(name: str) -> str:
        return name.strip().lower() if alike else criterion_key(name)

    scores: dict[str, int] = {}
    for item in answer.criteria:
        key = key_of(item.name)
        if key in scores:
            raise ScoringError(f"criterion {item.name!r} was scored twice")
        scores[key] = item.score
    wanted = {key_of(name) for name in names}
    if set(scores) != wanted:
        raise ScoringError("the answer did not score exactly the rubric's criteria")
    total = sum(c.weight for c in rubric.criteria)
    weighted = sum(c.weight * scores[key_of(c.name)] for c in rubric.criteria)
    return round(weighted / total * 10, 1)


#: Extracted posting facts that never reach the scoring prompt or its input hash (CH-98/CH-114).
HIDDEN_FIELDS = frozenset({"preferred_skills"})


def posting_facts(job: Job) -> dict[str, object]:
    """Return the extracted facts for scoring: all but nice-to-have skills and misread values."""
    fields = believable_facts((job.structured_fields or {}).get("fields") or {}, job.raw_text)
    if job.raw_text:
        for name in ("graduation_earliest", "graduation_latest"):
            stated = date.fromisoformat(fields[name]) if fields.get(name) else None
            if not states_year(f"{job.title}\n{job.raw_text}", stated):
                fields[name] = None  # the model's guess at a year
        starts = str(fields.get("start_date") or "")[:4]
        if starts and not re.search(
            rf"(?<!\d){starts}(?!\d)|['\u2018\u2019/\u2013-]\s?{starts[2:]}(?![\d/])",
            f"{job.title}\n{job.raw_text}",
        ):
            fields["start_date"] = None  # "New graduates start on July 6" (CH-327)
    return {k: v for k, v in fields.items() if k not in HIDDEN_FIELDS}


def facts_line(job: Job) -> str:
    """Describe the extracted facts, with facts the posting didn't state shown as "unknown"."""
    facts = posting_facts(job)
    if not facts:
        return "none extracted"
    return ", ".join(
        f"{key}={'unknown' if value in (None, [], '') else value}" for key, value in facts.items()
    )


def preferences_text(
    doc: ProfileDoc,
    preferences: Preferences | None,
    hide: Hide | None = None,
    today: date | None = None,
) -> str:
    """Describe what the person wants and their schooling for the prompt (no name, no contacts).

    With `today`, a graduation that is over is told as such. What decides whether jobs are scored
    again leaves it out: the day you graduate should not cost a scoring of every job (CH-373).
    """
    lines: list[str] = []
    for entry in doc.education:
        done = has_graduated(entry.graduation, today) if today else False
        word = "graduated" if done else "expected graduation"
        when = f", {word} {entry.graduation:%B %Y}" if entry.graduation else ""
        lines.append(f"Degree: {entry.degree}, {entry.school}{when}")
    if preferences is not None:
        hard = preferences.hard_constraints
        where = ", ".join(hard.locations) or "anywhere"
        modes = [
            f"{name} {'ok' if allowed else 'not ok'}"
            for name, allowed in (
                ("remote", hard.remote_ok),
                ("hybrid", hard.hybrid_ok),
                ("onsite", hard.onsite_ok),
            )
        ]
        lines.append(f"Locations: {where}; work modes: {', '.join(modes)}")
        if hard.min_salary_usd:
            lines.append(f"Minimum salary: ${hard.min_salary_usd:,}")
        timeline = preferences.timeline
        if timeline.earliest_start or timeline.latest_start:
            lines.append(
                f"Wants to start between {timeline.earliest_start or 'any time'} "
                f"and {timeline.latest_start or 'any time'}"
            )
        if preferences.also_qualified_fields:
            lines.append(f"Also qualified in: {', '.join(preferences.also_qualified_fields)}")
    return personal_text("\n".join(lines) or "not stated", doc.name, doc.aliases, hide)


def input_hash(
    job: Job,
    doc: ProfileDoc,
    facts: ProfileFacts | None = None,
    preferences: Preferences | None = None,
    profile_epoch: int | None = None,
) -> str:
    """Hash what a score depends on besides the prompt and rubric: profile, posting, and facts.

    With a `profile_epoch` (the nightly run, CH-115) the profile enters the hash only as that
    number, which rises when the profile has changed meaningfully; without one, every change counts.
    Of a long posting only what the model sees counts, so those scored without their last lines are
    scored once more (CH-345).
    """
    profile = (
        [f"profile-epoch:{profile_epoch}"]
        if profile_epoch is not None
        else [profile_text(doc, facts), preferences_text(doc, preferences)]
    )
    material = json.dumps(
        [*profile, job.title, fitted(job.raw_text or "", MAX_POSTING_CHARS), posting_facts(job)],
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(material.encode()).hexdigest()


def profile_snapshot(
    doc: ProfileDoc,
    facts: ProfileFacts | None,
    preferences: Preferences | None,
    rubric: Rubric | None = None,
) -> dict[str, list[str]]:
    """Describe the profile for change detection (see `profile/changes.py`).

    Everything goes through `personal_text` first, so the stored snapshot holds only what a model
    would be sent: no name, email, phone number, or link.
    """

    def safe(text: str) -> str:
        return personal_text(text, doc.name, doc.aliases)

    skills = [*doc.skills, *(facts.skills if facts else [])]
    return build_snapshot(
        education=[safe(f"{e.degree} {e.school}") for e in doc.education],
        skills=[safe(skill) for skill in skills],
        interests=[safe(item) for item in doc.interests],
        preferences=[safe(line) for line in preferences_text(doc, preferences).splitlines()],
        about=safe(doc.about),
        facts=safe(facts_text(facts, doc)),
        rubric=[
            f"version {rubric.version}",
            *(safe(f"{c.name} {c.weight} {c.description}") for c in rubric.criteria),
        ]
        if rubric
        else None,
    )


def build_request(
    job: Job,
    doc: ProfileDoc,
    rubric: Rubric,
    facts: ProfileFacts | None = None,
    preferences: Preferences | None = None,
    hide: Hide | None = None,
) -> LLMRequest:
    """Build the (PERSONAL tier) request for one job."""
    prompt = render(
        load_prompt(PROMPT_NAME, PROMPT_VERSION),
        profile=profile_text(doc, facts, hide),
        rubric=rubric_text(rubric, doc.name, doc.aliases),
        company=job.company.name,
        title=job.title,
        preferences=preferences_text(doc, preferences, hide, user_day(utcnow())),
        facts=facts_line(job),
        posting=fitted(job.raw_text or "(no description)", MAX_POSTING_CHARS),
    )
    return LLMRequest(prompt=prompt, tier=PrivacyTier.PERSONAL, max_tokens=900, essential=True)


def _told_apart(rubric: Rubric) -> Rubric:
    """Return `rubric` with a number on names that became the same ("Near [contact]", twice)."""
    names = [c.name for c in rubric.criteria]
    criteria = [
        c.model_copy(update={"name": f"{c.name} {number}"}) if names.count(c.name) > 1 else c
        for number, c in enumerate(rubric.criteria, start=1)
    ]
    return rubric.model_copy(update={"criteria": criteria})


def score_job(
    session: Session,
    router: Router,
    job: Job,
    doc: ProfileDoc,
    rubric: Rubric,
    routes: Sequence[str],
    preferences: Preferences | None = None,
    profile_epoch: int | None = None,
    facts: ProfileFacts | None = None,
) -> Assessment | None:
    """Score `job` and save it. Returns None if it failed a filter or is already scored.

    `facts` are the accepted resume facts; without them they are read from `session` (an eval has
    a database of its own). Raises `Postponed` when the same question failed several nights.
    """
    assessment = session.scalars(select(Assessment).where(Assessment.job_id == job.id)).first()
    if assessment is None or not assessment.filter_passed:
        return None  # run the filters first; filtered jobs are not scored
    facts = facts if facts is not None else accepted_facts(session)
    digest = input_hash(job, doc, facts, preferences, profile_epoch)
    if (
        assessment.fit_score is not None
        and assessment.prompt_version == PROMPT_VERSION
        and assessment.rubric_version == rubric.version
        and assessment.input_hash == digest
    ):
        return None
    hide = contact_remover(session)
    # What the model sees, and answers by name.
    safe = _told_apart(safe_rubric(rubric, doc.name, doc.aliases, hide))
    question = (digest, PROMPT_VERSION, rubric.version, router.models(routes))
    with limited_tries(session, job, "scoring", *question):
        answer, response = complete_validated_detailed(
            router,
            request_without_contacts(
                session, build_request(job, doc, safe, facts, preferences, hide)
            ),
            ScoreAnswer,
            routes,
            check=lambda parsed: combine(safe, parsed),
        )
    assessment.fit_score = combine(safe, answer)
    names = {criterion_key(c.name): c.name for c in rubric.criteria}  # the rubric's own spelling
    alike = len(names) < len(rubric.criteria)
    assessment.criteria_scores = [
        item.model_dump()
        | {"name": item.name if alike else names.get(criterion_key(item.name), item.name)}
        for item in answer.criteria
    ]
    assessment.explanation = answer.explanation
    assessment.model_used = f"{response.provider}:{response.model}"
    assessment.prompt_version = PROMPT_VERSION
    assessment.rubric_version = rubric.version
    assessment.input_hash = digest
    session.commit()
    return assessment


#: One point of `internship_rank_penalty` (a 0 to 10 scale) is this many fit-score points (of 100).
PENALTY_SCALE = 10


def is_internship(job: Job) -> bool:
    """Say whether extraction found this job to be an internship."""
    return bool(job.structured_fields.get("fields", {}).get("level") == "internship")


def current_internship_penalty() -> float:
    """Return the user's `internship_rank_penalty` (0 when unset or the file is unusable)."""
    try:
        preferences = load_preferences()
    except ProfileFileError:
        return 0.0
    return preferences.internship_rank_penalty if preferences else 0.0


def current_rank_adjustments() -> dict[str, Any]:
    """Return the keyword arguments for `ranked_jobs` from the user's preferences and settings."""
    try:
        settings = load_settings()
    except SettingsError:
        settings = Settings()
    return {
        "internship_penalty": current_internship_penalty(),
        "stale_after_days": settings.stale_after_days,
        "stale_penalty": settings.stale_penalty_points,
        "urgent_within_days": settings.urgent_within_days,
        "urgency_bonus": settings.urgency_bonus_points,
        "zone": ZoneInfo(settings.timezone),
    }


def why_moved(
    job: Job,
    now: datetime,
    internship_penalty: float = 0.0,
    stale_after_days: int = 21,
    stale_penalty: float = 0.0,
    urgent_within_days: int = 7,
    urgency_bonus: float = 0.0,
    zone: tzinfo = UTC,
) -> list[str]:
    """Say what moves a job in the order of `ranked_jobs`, besides its score (CH-359)."""
    reasons = []
    if internship_penalty and is_internship(job):
        reasons.append(f"{internship_penalty * PENALTY_SCALE:g} points lower as an internship")
    if stale_penalty and age_days(job, now, zone) > stale_after_days:
        reasons.append(f"{stale_penalty:g} points lower because the posting is old")
    left = days_left(job, now, zone)
    if urgency_bonus and left is not None and left <= urgent_within_days:
        reasons.append(f"{urgency_bonus:g} points higher because its deadline is close")
    if deadline_passed(job, now, zone):
        reasons.append("after all others because its deadline has passed")
    return reasons


def ranked_jobs(
    session: Session,
    limit: int = 20,
    internship_penalty: float = 0.0,
    stale_after_days: int = 21,
    stale_penalty: float = 0.0,
    urgent_within_days: int = 7,
    urgency_bonus: float = 0.0,
    zone: tzinfo = UTC,
    now: datetime | None = None,
) -> list[tuple[Job, Assessment]]:
    """Return open, original (not duplicate) jobs that passed the filters, best score first.

    `internship_penalty` (0 to 10) ranks internships a little lower, and a posting older than
    `stale_after_days` loses `stale_penalty` points of 100. A posting whose deadline is within
    `urgent_within_days` days (in the user's `zone`) gains `urgency_bonus` points (CH-243).
    One whose deadline has passed comes last: boards often keep listing it (CH-291). These
    only change the order: the stored fit score is never touched, and no job is hidden for its age.
    """
    query = (
        select(Job, Assessment)
        .join(Assessment, Assessment.job_id == Job.id)
        .where(
            Assessment.filter_passed.is_(True),
            Assessment.fit_score.is_not(None),
            Job.status != "closed",
        )
    )
    query = only_visible_copies(query).order_by(Assessment.fit_score.desc(), Job.id)
    today = now or utcnow()
    rows = [(job, assessment) for job, assessment in session.execute(query)]

    def adjusted(row: tuple[Job, Assessment]) -> tuple[bool, float, int, int]:
        job, assessment = row
        score = assessment.fit_score or 0.0
        score -= internship_penalty * PENALTY_SCALE * is_internship(job)
        score -= stale_penalty * (age_days(job, today, zone) > stale_after_days)
        left = days_left(job, today, zone)
        score += urgency_bonus * (left is not None and left <= urgent_within_days)
        newest = -posting_date(job, zone)[0].toordinal()  # of equal scores, as in Browse (CH-349)
        return (deadline_passed(job, today, zone), -score, newest, job.id)

    return sorted(rows, key=adjusted)[:limit]
