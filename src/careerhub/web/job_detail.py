"""What the Job detail page shows for one job (CH-141). Read-only; nothing is changed or sent.

Every part has an empty state: a job that was never scored has no rubric breakdown, one nobody
knows at has no contacts, and so on. The posting text is untrusted and is only ever shown as
escaped plain text.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.localtime import user_day
from careerhub.core.models import Application, Assessment, Job, Source, utcnow
from careerhub.core.settings import load_settings
from careerhub.modules.jobs.applications import STATUS_LABELS, open_posting
from careerhub.modules.jobs.muse import VIA
from careerhub.modules.jobs.reactions import current_reaction
from careerhub.modules.jobs.scoring import current_rank_adjustments
from careerhub.modules.jobs.store import ended_at_the_company, first_listed
from careerhub.modules.jobs.tailoring import notes_are_old
from careerhub.modules.network import WarmPath, warm_paths
from careerhub.modules.network.schools import alumni_search_link, my_schools
from careerhub.profile.eligibility import work_rights_of
from careerhub.profile.files import load_preferences
from careerhub.web.plain import first_sentence, plain
from careerhub.web.shortlist import (
    criteria_shown,
    deadline_of,
    from_muse,
    posting_footnotes,
    safe_link,
    salary_text,
    stated_fields,
    tailoring_notes,
    visa_note,
)

MAX_CONTACTS = 5


@dataclass(frozen=True)
class JobDetail:
    """One job, ready for the template."""

    job_id: int
    title: str
    company: str
    location: str | None
    salary: str | None
    link: str | None
    #: The status in the user's Tracker, in words, or that the posting has closed.
    status: str | None
    first_seen: date
    score: float | None
    reason: str | None
    explanation: str | None
    criteria: list[dict[str, Any]]
    summary: str | None
    role_focus: str | None
    filter_reasons: list[str]
    filter_uncertain: list[str]
    tailoring: dict[str, list[str]] | None
    #: True when the notes were written for another resume file than the one there now (CH-367).
    tailoring_is_old: bool
    contacts: list[WarmPath]
    alumni_link: str | None
    alumni_school: str | None
    deadline: date | None
    footnotes: tuple[str, ...]
    source_credit: str | None
    reaction: str | None
    posting: str
    #: A work-visa note for a job abroad, as on the cards (CH-234).
    visa_flag: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def status_of(session: Session, job: Job) -> str | None:
    """Say where the job stands for the user. "new" and "stale" are words for the program only."""
    application = session.scalars(select(Application).where(Application.job_id == job.id)).first()
    parts = []
    if application is not None:
        label = STATUS_LABELS.get(application.status, application.status)
        parts.append(f"in your Tracker: {label}")
    # The same rule as the Tracker: closed only when no posting of it is still open (CH-360).
    if open_posting(session, job) is None:
        parts.append("the posting has closed")
    return " \u00b7 ".join(parts) or None


def gather_job(session: Session, job_id: int, now: datetime | None = None) -> JobDetail | None:
    """Collect everything about job `job_id`, or None if there is no such job."""
    job = session.get(Job, job_id)
    if job is None:
        return None
    now = now or utcnow()
    assessment = session.scalars(select(Assessment).where(Assessment.job_id == job.id)).first()
    fit = assessment.fit_score if assessment else None
    results = (assessment.filter_results if assessment else None) or {}
    adjustments = current_rank_adjustments()
    slug = load_settings().linkedin_school_slug
    schools = my_schools(session) if slug else []
    fields = stated_fields(job)
    source = session.get(Source, job.source_id)
    preferences = load_preferences()
    return JobDetail(
        job_id=job.id,
        title=job.title,
        company=job.company.name,
        location=job.location,
        salary=salary_text(job),
        link=safe_link((open_posting(session, job) or job).url),
        status=status_of(session, job),
        first_seen=user_day(job.first_seen_at),
        score=fit,
        reason=first_sentence(plain(assessment.explanation))
        if assessment and assessment.explanation
        else None,
        explanation=plain(assessment.explanation or "") or None if assessment else None,
        criteria=criteria_shown(assessment),
        summary=_text(fields.get("summary")),
        role_focus=_text(fields.get("role_focus")),
        filter_reasons=[str(r) for r in results.get("reasons", [])],
        filter_uncertain=[str(r) for r in results.get("uncertain", [])],
        tailoring=tailoring_notes(assessment) if assessment else None,
        tailoring_is_old=assessment is not None and notes_are_old(assessment),
        contacts=warm_paths(session, job.company_id, limit=MAX_CONTACTS),
        alumni_link=alumni_search_link(slug, job.company.name),
        alumni_school=schools[0] if schools else None,
        deadline=deadline_of(job),
        footnotes=posting_footnotes(
            job,
            now,
            adjustments,
            first_listed(session, [job]).get(job.id),
            job.id in ended_at_the_company(session, [job]),
        ),
        source_credit=VIA if from_muse(session, job) else (source.name if source else None),
        reaction=current_reaction(session, job.id),
        posting=job.raw_text or "",
        visa_flag=visa_note(job, work_rights_of(preferences)),
    )


def _text(value: object) -> str | None:
    """Return `value` as text if it is a non-empty string."""
    return value if isinstance(value, str) and value.strip() else None
