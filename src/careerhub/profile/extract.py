"""Understand the resume and transcript: structured facts for the user to review (CH-91).

A Personal-tier model task, `profile_extract`, reads the document's text after the name, contact
details, and (for transcripts) identity numbers and addresses have been removed, and returns
`ProfileFacts`. The answer is validated (retry once, then escalate). Results are saved as
**pending** proposals with the file's hash and are redone only when the file or prompt changes;
nothing counts as fact until the user accepts it (CH-110). The call is not `essential`, so the
monthly budget pauses it first. Facts typed into `profile.md` always win over extracted ones.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.models import ProfileExtraction
from careerhub.llm import LLMRequest, PrivacyTier, Router
from careerhub.llm.lenient import LenientAnswer
from careerhub.llm.validated import complete_validated_detailed
from careerhub.profile.contact_names import contact_remover, request_without_contacts
from careerhub.profile.documents import latex_parts, read_document
from careerhub.profile.models import ProfileDoc
from careerhub.profile.redact import Hide, personal_text, transcript_text
from careerhub.prompts import load_prompt, render

PROMPT_NAME = "profile_extract"
PROMPT_VERSION = 2
MAX_DOCUMENT_CHARS = 30_000
#: The end of a longer document that is still sent: a transcript's newest term and its GPA.
_END_CHARS = 10_000
#: A GPA, alone or with its scale: "3.87", "3.87/4.00", "3.87 out of 4".
_GPA = re.compile(r"\s*(\d+(?:\.\d+)?)\s*(?:(?:/|out of\b)\s*(\d+(?:\.\d+)?)?|$)")
_Text = Field(default=None, max_length=300)


class Experience(LenientAnswer):
    """A job, internship, or activity."""

    role: str = Field(default="", max_length=200)
    organization: str | None = _Text
    start: str | None = Field(default=None, max_length=40)
    end: str | None = Field(default=None, max_length=40)
    points: list[str] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def _says_which(self) -> Experience:
        """Keep "Red Cross, 2024" without a role: the prompt asks for null where none is stated."""
        if not self.role and not self.organization:
            raise ValueError("needs a role or an organization")
        self.role = self.role or "Role not stated"
        return self


class EducationFact(LenientAnswer):
    """A school and degree."""

    school: str = Field(max_length=200)
    degree: str | None = _Text
    #: "associate", "bachelor", "master", or "phd" when the model could tell (else None).
    level: str | None = Field(default=None, max_length=20)
    graduation: str | None = Field(default=None, max_length=40)


class Course(LenientAnswer):
    """A course with its grade and term."""

    code: str | None = Field(default=None, max_length=40)
    title: str = Field(default="", max_length=200)
    grade: str | None = Field(default=None, max_length=10)
    term: str | None = Field(default=None, max_length=40)

    @model_validator(mode="after")
    def _says_which(self) -> Course:
        """Keep "PHYS 201, A" without a title: some transcripts list only codes."""
        if not self.title and not self.code:
            raise ValueError("needs a title or a code")
        return self


class Project(LenientAnswer):
    """A project."""

    name: str = Field(max_length=200)
    description: str | None = Field(default=None, max_length=600)


class ProfileFacts(LenientAnswer):
    """Everything the model may say about a document. Missing facts stay empty."""

    experiences: list[Experience] = Field(default_factory=list, max_length=15)
    education: list[EducationFact] = Field(default_factory=list, max_length=5)
    courses: list[Course] = Field(default_factory=list, max_length=80)
    gpa: float | None = Field(default=None, ge=0, le=5)
    skills: list[str] = Field(default_factory=list, max_length=40)
    projects: list[Project] = Field(default_factory=list, max_length=15)
    awards: list[str] = Field(default_factory=list, max_length=15)

    @field_validator("gpa", mode="before")
    @classmethod
    def _read_gpa(cls, value: object) -> object:
        """Read "3.87/4.00" as 3.87. One on another scale ("92/100") is left out, never guessed."""
        stated = _GPA.match(str(value)) if isinstance(value, str | int | float) else None
        if stated is None or max(float(stated[1]), float(stated[2] or 0)) > 5:
            return None
        return float(stated[1])


Kind = Literal["resume", "transcript"]


def file_sha256(path: Path) -> str:
    """Hash the file's bytes, so a changed file is extracted again.

    The files a LaTeX resume is split into count too.
    """
    digest = hashlib.sha256(path.read_bytes())
    if path.suffix.lower() == ".tex":
        for part in latex_parts(path)[1]:
            digest.update(part.read_bytes())
    return digest.hexdigest()


class NoFacts(ValueError):
    """An answer held no facts. The message never quotes the answer."""

    safe_message = True


def _fitted(text: str) -> str:
    """Cut the middle out of a very long document: its start and its end say the most."""
    if len(text) <= MAX_DOCUMENT_CHARS:
        return text
    return f"{text[: MAX_DOCUMENT_CHARS - _END_CHARS]}\n[...]\n{text[-_END_CHARS:]}"


def _says_something(facts: ProfileFacts) -> None:
    """Raise `NoFacts` for an answer with none of the fields asked for, such as one in a wrapper.

    Saved, it would mean "nothing in this file", and the file would not be read again (CH-336). An
    answer whose fields are all empty does mean that, and is not asked for every night.
    """
    if not facts.model_fields_set:
        raise NoFacts("none of the requested fields are at the top level of the answer")


def build_request(kind: Kind, text: str, doc: ProfileDoc, hide: Hide | None = None) -> LLMRequest:
    """Build the (PERSONAL tier, non-essential) request; the text is redacted here."""
    redact = transcript_text if kind == "transcript" else personal_text
    prompt = render(
        load_prompt(PROMPT_NAME, PROMPT_VERSION),
        kind=kind,
        document=_fitted(redact(text, doc.name, doc.aliases, hide)),
    )
    return LLMRequest(prompt=prompt, tier=PrivacyTier.PERSONAL, max_tokens=8000, essential=False)


def extract_and_save(
    session: Session,
    router: Router,
    kind: Kind,
    path: Path,
    doc: ProfileDoc,
    routes: Sequence[str],
) -> ProfileExtraction | None:
    """Extract facts from `path` and save them as a pending proposal.

    Returns None when this file and prompt version were already extracted, or when the document
    couldn't be read (the reader's problems are shown by `hub profile show`). Raises
    `ValidationFailed` if no route answers validly.
    """
    digest = file_sha256(path)
    existing = session.scalars(
        select(ProfileExtraction).where(
            ProfileExtraction.kind == kind,
            ProfileExtraction.file_sha256 == digest,
            ProfileExtraction.prompt_version == PROMPT_VERSION,
        )
    ).first()
    if existing is not None:
        return None
    document = read_document(path)
    if not document.text.strip():
        return None
    request = build_request(kind, document.text, doc, contact_remover(session))
    request = request_without_contacts(session, request)
    facts, response = complete_validated_detailed(
        router, request, ProfileFacts, routes, check=_says_something
    )
    row = ProfileExtraction(
        kind=kind,
        file_sha256=digest,
        prompt_version=PROMPT_VERSION,
        facts=facts.model_dump(mode="json"),
        status="pending",
        model_used=f"{response.provider}/{response.model}",
    )
    session.add(row)
    session.commit()
    return row
