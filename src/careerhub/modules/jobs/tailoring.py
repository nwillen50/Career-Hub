"""Tailoring notes: how to present oneself for a shortlisted job (build step 8).

A model reads the user's profile and resume text and the posting, and writes three short lists:
what to lead with, gaps to address, and suggested resume edits. These are **notes for the user**:
nothing here edits the resume, writes an application, or sends anything.

Privacy: calls are tier PERSONAL. Before anything goes to a model, email addresses, phone numbers,
web addresses, and the user's name are removed from the resume and the profile text (the model
doesn't need them). The call is not `essential`, so the monthly budget pauses it first. Results
are saved on the job's `Assessment` with the prompt version and a hash of the resume, so they are
redone only when the prompt or the resume changes.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.models import Assessment, Job
from careerhub.llm import LLMRequest, PrivacyTier, Router
from careerhub.llm.lenient import LenientAnswer
from careerhub.llm.validated import complete_validated_detailed
from careerhub.modules.jobs.extract import fitted
from careerhub.modules.jobs.scoring import profile_text
from careerhub.modules.jobs.tries import limited_tries
from careerhub.profile.contact_names import contact_remover, request_without_contacts
from careerhub.profile.extract import ProfileFacts, file_sha256
from careerhub.profile.facts import accepted_facts
from careerhub.profile.inputs import ResumeFiles, find_resume
from careerhub.profile.models import ProfileDoc
from careerhub.profile.redact import Hide, personal_text
from careerhub.prompts import load_prompt, render

PROMPT_NAME = "tailor_job"
PROMPT_VERSION = 2
MAX_RESUME_CHARS = 8_000
MAX_POSTING_CHARS = 6_000


class TailoringNotes(LenientAnswer):
    """The model's advice: three short lists."""

    lead_with: list[str] = Field(default_factory=list, max_length=5)
    gaps: list[str] = Field(default_factory=list, max_length=5)
    resume_suggestions: list[str] = Field(default_factory=list, max_length=5)


class EmptyNotes(ValueError):
    """An answer held no notes. The message never quotes the answer."""

    safe_message = True


def _has_notes(notes: TailoringNotes) -> None:
    """Raise `EmptyNotes` for an answer with nothing to show, such as one in a wrapper (CH-338)."""
    if not any(notes.model_dump().values()):
        raise EmptyNotes("lead_with, gaps and resume_suggestions are all empty or missing")


def resume_for_model(
    resume_text: str, name: str = "", aliases: Sequence[str] = (), hide: Hide | None = None
) -> str:
    """Return the resume text with contact details and the name removed, cut to length.

    `resume_text` is plain text from any format (see `careerhub.profile.documents`).
    """
    return personal_text(resume_text, name, aliases, hide)[:MAX_RESUME_CHARS]


def preferred_skills(job: Job) -> list[str]:
    """Return the nice-to-have skills extracted from the posting (strings only)."""
    fields = (job.structured_fields or {}).get("fields") or {}
    skills = fields.get("preferred_skills") or []
    return [str(skill) for skill in skills]


def build_request(
    job: Job,
    doc: ProfileDoc,
    resume_text: str,
    facts: ProfileFacts | None = None,
    hide: Hide | None = None,
) -> LLMRequest:
    """Build the (PERSONAL tier, non-essential) request for one job."""
    prompt = render(
        load_prompt(PROMPT_NAME, PROMPT_VERSION),
        profile=profile_text(doc, facts, hide),
        resume=resume_text,
        company=job.company.name,
        title=job.title,
        preferred=", ".join(preferred_skills(job)) or "none listed",
        posting=fitted(job.raw_text or "(no description)", MAX_POSTING_CHARS),
    )
    return LLMRequest(prompt=prompt, tier=PrivacyTier.PERSONAL, max_tokens=900, essential=False)


def _file_hash(resume: ResumeFiles | None) -> str | None:
    """Return the hash of the resume file, or None when there is none to read."""
    try:
        return file_sha256(resume.main) if resume else None
    except OSError:
        return None


def _words_hash(text: str) -> str:
    """Hash a resume's words, so that new margins or a fresh export are no new resume."""
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def notes_are_old(assessment: Assessment) -> bool:
    """Say whether the saved notes were written for a resume with other words than today's.

    Notes are renewed for the next few jobs only. Unknown (notes from before CH-367) isn't old, and
    neither is a resume that isn't there now. The file is read only when it is another one.
    """
    saved = assessment.tailoring or {}
    resume, _ = find_resume()
    now = _file_hash(resume)
    if resume is None or now is None or saved.get("resume_file") in (None, now):
        return False
    return _words_hash(resume.text()) != saved.get("resume_words")


def tailor_job(
    session: Session,
    router: Router,
    job: Job,
    doc: ProfileDoc,
    resume_text: str,
    routes: Sequence[str],
    profile_epoch: int | None = None,
) -> TailoringNotes | None:
    """Write and save tailoring notes. Returns None if the job isn't scored or is up to date.

    Raises `Postponed` when the same question failed several nights.
    """
    assessment = session.scalars(select(Assessment).where(Assessment.job_id == job.id)).first()
    if assessment is None or assessment.fit_score is None:
        return None  # only scored (shortlisted) jobs get notes
    resume = resume_for_model(resume_text, doc.name, doc.aliases)
    facts = accepted_facts(session)
    # with an epoch (CH-115) the profile counts only once it has changed meaningfully
    about_me = (
        profile_text(doc, facts) if profile_epoch is None else f"profile-epoch:{profile_epoch}"
    )
    wanted = ", ".join(preferred_skills(job))
    material = (
        f"{resume}\n{about_me}\n{job.company.name}\n{job.title}\n{job.raw_text or ''}\n{wanted}"
    )
    digest = hashlib.sha256(material.encode()).hexdigest()
    saved = assessment.tailoring or {}
    done = any((saved.get("notes") or {}).values())  # empty ones were saved before CH-338
    if (
        done
        and saved.get("prompt_version") == PROMPT_VERSION
        and saved.get("resume_sha256") == digest
    ):
        return None
    # Only what is sent, not the digest: adding a contact must not pay for new notes (CH-324).
    hide = contact_remover(session)
    resume = resume_for_model(resume_text, doc.name, doc.aliases, hide)
    with limited_tries(session, job, "tailoring", digest, PROMPT_VERSION, router.models(routes)):
        notes, response = complete_validated_detailed(
            router,
            request_without_contacts(session, build_request(job, doc, resume, facts, hide)),
            TailoringNotes,
            routes,
            check=_has_notes,
        )
    assessment.tailoring = {
        "notes": notes.model_dump(),
        "prompt_version": PROMPT_VERSION,
        "resume_sha256": digest,
        "resume_file": _file_hash(find_resume()[0]),
        "resume_words": _words_hash(resume_text),
        "model": f"{response.provider}:{response.model}",
    }
    session.commit()
    return notes
