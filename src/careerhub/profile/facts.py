"""Review extracted facts and use the accepted ones (CH-110).

Facts read from the resume and transcript (CH-91) are **pending** until the user accepts them.
`accepted_facts` merges the accepted resume and transcript extractions; `facts_text`
turns them into a short block for scoring and tailoring prompts. Anything typed into `profile.md`
wins: a skill or school already there is not repeated, and extracted education for a school the
user listed is dropped.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.models import ProfileExtraction
from careerhub.profile.eligibility import degree_level, education_level, same_school
from careerhub.profile.extract import EducationFact, ProfileFacts, file_sha256
from careerhub.profile.inputs import find_resume, find_transcript
from careerhub.profile.models import ProfileDoc

MAX_FACTS_CHARS = 3_000


class UnknownExtraction(Exception):
    """No pending extraction has that number."""


def pending(session: Session) -> list[ProfileExtraction]:
    """Return the extractions waiting for a decision, oldest first."""
    query = select(ProfileExtraction).where(ProfileExtraction.status == "pending")
    return list(session.scalars(query.order_by(ProfileExtraction.id)))


def decide(session: Session, extraction_id: int, accept: bool) -> ProfileExtraction:
    """Accept or reject a pending extraction. Raises `UnknownExtraction` if it isn't pending."""
    row = session.get(ProfileExtraction, extraction_id)
    if row is None or row.status != "pending":
        raise UnknownExtraction(f"No pending facts numbered {extraction_id}.")
    row.status = "accepted" if accept else "rejected"
    session.commit()
    return row


def counts(session: Session) -> dict[str, int]:
    """Return how many extractions are in each status (numbers only)."""
    rows = session.scalars(select(ProfileExtraction.status)).all()
    return {s: rows.count(s) for s in ("pending", "accepted", "rejected")}


def _file_in_use(kind: str) -> str | None:
    """Return the hash of the resume or transcript now in `inputs/`, or None if there isn't one."""
    if kind == "resume":
        resume, _ = find_resume()
        path = resume.main if resume else None
    else:
        path, _ = find_transcript()
    try:
        return file_sha256(path) if path else None
    except OSError:
        return None


def education_in(facts: ProfileFacts | None) -> list[EducationFact]:
    """Return the accepted education entries that name a degree or its level."""
    return [entry for entry in facts.education if entry.degree or entry.level] if facts else []


def accepted_facts(session: Session) -> ProfileFacts | None:
    """Merge the accepted resume and transcript facts; None if nothing is accepted.

    Of several accepted sets, the one read from the file now in `inputs/` is used, so putting an
    earlier resume back brings its facts back (CH-270). If none was, the newest is used.
    """
    parts: list[ProfileFacts] = []
    for kind in ("resume", "transcript"):
        rows = session.scalars(
            select(ProfileExtraction)
            .where(ProfileExtraction.kind == kind, ProfileExtraction.status == "accepted")
            .order_by(ProfileExtraction.id.desc())
        ).all()
        if not rows:
            continue
        current = _file_in_use(kind) if len({r.file_sha256 for r in rows}) > 1 else None
        row = next((r for r in rows if r.file_sha256 == current), rows[0])
        parts.append(ProfileFacts.model_validate(row.facts))
    if not parts:
        return None
    merged = ProfileFacts()
    for part in parts:
        merged.experiences += part.experiences
        merged.education += part.education
        merged.courses += part.courses
        merged.skills += part.skills
        merged.projects += part.projects
        merged.awards += part.awards
        merged.gpa = merged.gpa if merged.gpa is not None else part.gpa
    return merged


def new_education(facts: ProfileFacts, doc: ProfileDoc) -> list[EducationFact]:
    """Return the degrees of a resume that `profile.md` doesn't have.

    `profile.md` wins for the same degree at the same school, also if it writes the school shorter.
    A master's there beside a bachelor's you typed is another degree (CH-355).
    """

    def is_typed(fact: EducationFact) -> bool:
        level = education_level(fact)
        there = {
            degree_level(e.degree) for e in doc.education if same_school(e.school, fact.school)
        }
        # A level that can't be read may be this one, unless a clear one stands beside it: "BS" and
        # "Certificate in Ethics".
        return bool(there) and (level is None or level in there or there == {None})

    return [fact for fact in facts.education if not is_typed(fact)]


def _education_line(fact: EducationFact) -> str:
    when = f", graduation {fact.graduation}" if fact.graduation else ""
    return f"Education: {fact.degree or fact.level or 'degree not stated'}, {fact.school}{when}"


def facts_text(
    facts: ProfileFacts | None,
    doc: ProfileDoc,
    limit: int | None = MAX_FACTS_CHARS,
    every_school: bool = False,
) -> str:
    """Describe accepted facts for a prompt, leaving out what `profile.md` already says.

    Short facts (education, GPA, skills, awards) come first. When everything together is longer than
    `limit`, projects, courses, and each job's points are shortened, so a long transcript never
    pushes a skill or a project out (CH-285). `limit=None` (pages where you review facts) cuts
    nothing. With `every_school`, degrees that `profile.md` has are listed too: accepting one also
    accepts its graduation date, which decides what jobs you see (CH-355).
    """
    if facts is None:
        return ""
    typed_skills = {s.strip().lower() for s in doc.skills}
    short: list[str] = []
    for school in facts.education if every_school else new_education(facts, doc):
        short.append(_education_line(school))
    if facts.gpa is not None:
        short.append(f"GPA: {facts.gpa}")
    extra_skills = [s for s in facts.skills if s.strip().lower() not in typed_skills]
    if extra_skills:
        short.append(f"More skills: {', '.join(extra_skills)}")
    if facts.awards:
        short.append(f"Awards: {', '.join(facts.awards)}")
    projects = [f"Project: {p.name}. {p.description or ''}".strip() for p in facts.projects]
    jobs = []
    for job in facts.experiences:
        when = f" ({job.start or '?'} to {job.end or '?'})" if job.start or job.end else ""
        points = "; ".join(job.points)
        jobs.append(f"Experience: {job.role} at {job.organization or 'unknown'}{when}. {points}")
    courses = []
    if facts.courses:
        listed = ", ".join(
            f"{' '.join(filter(None, (c.code, c.title)))} ({c.grade or '-'})" for c in facts.courses
        )
        courses.append(f"Courses: {listed}")
    everything = "\n".join([*short, *projects, *jobs, *courses])
    if limit is None or len(everything) <= limit:
        return everything
    # Short facts take what they need. A part of the rest is held back for projects and courses;
    # what the jobs before them don't use goes to them too.
    short = _shorten(short, limit * 2 // 3)
    room = limit - _length(short)
    for_courses = min(_length(courses), room // 4)
    jobs = _shorten(jobs, room - min(_length(projects), room // 3) - for_courses)
    room -= _length(jobs)
    projects = _shorten(projects, room - for_courses)
    courses = _shorten(courses, room - _length(projects))
    return "\n".join([*short, *projects, *jobs, *courses])[:limit]


def _length(lines: list[str]) -> int:
    """Count the characters of `lines`, with a line break after each."""
    return sum(len(line) + 1 for line in lines)


#: A line cut shorter than this says nothing useful, so the last lines are dropped instead.
_MIN_LINE = 60


def _shorten(lines: list[str], budget: int) -> list[str]:
    """Shorten the longest `lines` until they fit in `budget`; drop the last ones if they can't."""
    while lines:
        room = _room_per_line(lines, budget)
        if room is None:
            return lines
        if room >= _MIN_LINE:
            return [x if len(x) < room else x[: room - 2] + "\u2026" for x in lines]
        lines = lines[:-1]
    return []


def _room_per_line(lines: list[str], budget: int) -> int | None:
    """Return the length to cut long lines to (counting the line break), or None if all fit."""
    remaining = budget
    # shortest first: what a short line doesn't use is shared among the longer ones
    for done, length in enumerate(sorted(len(line) + 1 for line in lines)):
        room = remaining // (len(lines) - done)
        if length > room:
            return room
        remaining -= length
    return None
