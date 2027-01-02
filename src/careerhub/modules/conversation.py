"""The conversation panel's brain, part 1: read-only questions about ranked jobs (CH-158).

A question is answered by a model through the router at the Personal tier, from a small, redacted
context: the job's extracted facts, the stored fit explanation and criteria, and the rubric. The
answer is plain text. Nothing here can change a setting, send a message, apply, or fetch anything:
proposals that change preferences or the rubric come in later tickets (CH-159, CH-160), and always
wait for the user's Accept.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.localtime import user_day
from careerhub.core.models import Assessment, ConversationMessage, Job, utcnow
from careerhub.llm import BudgetExceeded, LLMRequest, PrivacyTier, PrivacyViolation, Router
from careerhub.llm.providers import ProviderError
from careerhub.llm.validated import ValidationFailed, complete_validated
from careerhub.modules.jobs.scoring import (
    current_rank_adjustments,
    posting_facts,
    rubric_text,
    why_moved,
)
from careerhub.modules.jobs.todo import undecided_jobs
from careerhub.modules.proposals import ConversationProposal, ProposalError, propose
from careerhub.modules.rubric_proposals import propose_rubric_change
from careerhub.modules.source_proposals import propose_source_change
from careerhub.profile.contact_names import contact_remover
from careerhub.profile.files import ProfileFileError
from careerhub.profile.redact import has_marker, personal_text
from careerhub.profile.rubric import Rubric
from careerhub.prompts import load_prompt, render

PROMPT_NAME = "conversation"
PROMPT_VERSION = 5
MAX_QUESTION_CHARS = 600
MAX_ANSWER_CHARS = 1500
TOP_JOBS_IN_CONTEXT = 5
HISTORY_SHOWN = 30


@dataclass(frozen=True)
class Answer:
    """What came back: the saved messages, or a plain-words reason there is no answer."""

    ok: bool
    text: str
    #: The id of the suggested preference change saved as a pending proposal, if there is one.
    proposal_id: int | None = None


#: A public job board's address. Links are removed from a question, and with it the board's name.
_BOARD = re.compile(
    r"(?:https?://)?(?:(?:job-)?boards\.(?P<greenhouse>greenhouse)\.io|jobs\.(?P<lever>lever)\.co"
    r"|jobs\.(?P<ashby>ashby)hq\.com)/(?!embed\b)(?P<token>[\w-]{2,60})(?![\w@-]|\.\w)\S*",
    re.IGNORECASE,
)


def name_boards(question: str) -> str:
    """Turn a job board's address into words, "greenhouse board acme", so the model can use it."""
    return _BOARD.sub(
        lambda m: f"{(m['greenhouse'] or m['lever'] or m['ashby']).lower()} board {m['token']}",
        question,
    )


def _job_block(
    job: Job, assessment: Assessment | None, rank: int | None, rubric: Rubric | None = None
) -> str:
    shown = {k: v for k, v in posting_facts(job).items() if v not in (None, [], "")}
    lines = [f"Job{f' #{rank}' if rank else ''}: {job.title} at {job.company.name}"]
    if job.location:
        lines.append(f"Location: {job.location}")
    if shown:
        lines.append(
            "Facts read from the posting: " + "; ".join(f"{k}={v}" for k, v in shown.items())
        )
    if assessment is not None and not assessment.filter_passed:
        # An older score would say "a great fit" about a job the user's rules hide (CH-338).
        reasons = (assessment.filter_results or {}).get("reasons") or ["no reason was saved"]
        lines.append(f"Hidden by the person's own rules: {'; '.join(map(str, reasons))}")
    elif assessment is not None and assessment.fit_score is not None:
        lines.append(f"Fit score: {assessment.fit_score:.0f} out of 100")
        if rubric is not None and assessment.rubric_version not in (None, rubric.version):
            lines.append(
                "This score is from before the rubric was last changed. The next nightly run "
                "scores the job again."
            )
        moved = why_moved(job, utcnow(), **current_rank_adjustments())
        if moved:
            lines.append(f"Its place in the order also counts: {'; '.join(moved)}")
        if assessment.explanation:
            lines.append(f"Why: {assessment.explanation}")
        for item in assessment.criteria_scores or []:
            lines.append(
                f"- {item.get('name', '')}: {item.get('score', '')}/10, {item.get('reason', '')}"
            )
    return "\n".join(lines)


def build_context(
    session: Session, rubric: Rubric | None, name: str, aliases: Sequence[str], job_id: int | None
) -> str:
    """Describe the job (or the jobs on Today) and the rubric, with personal details removed."""
    blocks = []
    if job_id is not None:
        job = session.get(Job, job_id)
        if job is not None:
            assessment = session.scalars(
                select(Assessment).where(Assessment.job_id == job.id)
            ).first()
            blocks.append(_job_block(job, assessment, None, rubric))
    else:
        for rank, (job, assessment) in enumerate(
            undecided_jobs(session, TOP_JOBS_IN_CONTEXT), start=1
        ):
            blocks.append(_job_block(job, assessment, rank, rubric))
    if rubric is not None:
        # the whole context goes through personal_text below, which also covers the rubric
        blocks.append("How jobs are scored (the rubric):\n" + rubric_text(rubric))
    context = "\n\n".join(blocks) or "No ranked jobs are waiting."
    # Without it, a model can't say what closes this week (CH-373).
    context = f"Today is {user_day(utcnow()):%A, %Y-%m-%d}.\n\n{context}"
    return personal_text(context, name, aliases, contact_remover(session))


def recent_messages(session: Session, job_id: int | None = None) -> list[ConversationMessage]:
    """Return the latest messages, oldest first (all of them, or only about one job)."""
    query = select(ConversationMessage)
    if job_id is not None:
        query = query.where(ConversationMessage.job_id == job_id)
    rows = list(session.scalars(query.order_by(ConversationMessage.id.desc()).limit(HISTORY_SHOWN)))
    return rows[::-1]


def ask(
    session: Session,
    router: Router,
    routes: Sequence[str],
    question: str,
    context: str,
    name: str,
    aliases: Sequence[str],
    job_id: int | None = None,
) -> Answer:
    """Answer `question` from `context`. Both messages are saved only if there is an answer."""
    question = " ".join(question.split())[:MAX_QUESTION_CHARS]
    if not question:
        return Answer(False, "Type a question first.")
    request = LLMRequest(
        prompt=render(
            load_prompt(PROMPT_NAME, PROMPT_VERSION),
            question=personal_text(
                name_boards(question), name, aliases, contact_remover(session, firsts=True)
            ),
            context=context,
        ),
        tier=PrivacyTier.PERSONAL,
        max_tokens=400,
        essential=False,  # a chat answer may pause when the budget is used up
    )
    try:
        parsed = complete_validated(
            router,
            request,
            ConversationProposal,
            list(routes),
            keep=lambda answer: not answer.dropped,  # "Ask again" must ask the model (CH-367)
        )
    except BudgetExceeded:
        return Answer(False, "The monthly model budget is used up, so questions are paused.")
    except PrivacyViolation:
        return Answer(
            False, "That model is not allowed to see personal data. Check `hub models routes`."
        )
    except (ProviderError, ValidationFailed):
        if router.turned_away.issuperset(routes):
            return Answer(
                False,
                "Your model refused the request: its key, its account or its name needs attention. "
                "Run hub models check to see which.",
            )
        return Answer(False, "No model could answer right now. Try again later.")
    reply = parsed.answer.strip()[:MAX_ANSWER_CHARS]
    proposal_id: int | None = None
    try:
        for change in (parsed.change, parsed.source, parsed.rubric):
            if change is not None and has_marker(change.model_dump_json()):
                raise ProposalError(
                    "part of it was hidden from the model, because it looks like a name or a "
                    "contact detail. Change it yourself on the Profile page or Sources."
                )
        if parsed.change is not None:
            proposal_id = propose(session, parsed.change).id
        elif parsed.source is not None:
            proposal_id = propose_source_change(session, parsed.source).id
        elif parsed.rubric is not None:
            proposal_id = propose_rubric_change(session, parsed.rubric).id
        elif parsed.dropped:
            raise ProposalError(
                "the suggestion could not be read. Ask again, or change it yourself on the Profile "
                "page."
            )
        given = [c for c in (parsed.change, parsed.source, parsed.rubric) if c is not None]
        if len(given) > 1 or (given and parsed.dropped):
            reply += "\n\n(Not suggested: a second change. Ask for it on its own.)"
    except (ProposalError, ProfileFileError) as problem:
        reply = f"{reply}\n\n(Not suggested: {problem})"
    session.add_all(
        [
            ConversationMessage(role="user", text=question, job_id=job_id),
            ConversationMessage(role="assistant", text=reply, job_id=job_id),
        ]
    )
    session.commit()
    return Answer(True, reply, proposal_id)
