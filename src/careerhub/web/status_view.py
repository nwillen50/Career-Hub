"""What the System status tab shows (CH-144): runs, sources, spending, models, readiness, waiting.

It only reads; the decision buttons go to `source_actions`. Nothing here shows a key, a prompt, a
profile detail, or a posting: only names, counts, times, dollars, and error type names that the run
log already keeps.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from careerhub.catchup import catchup_note
from careerhub.core.companies import pending_merges
from careerhub.core.models import LLMUsage, RunLog, Source, utcnow
from careerhub.core.runlog import CUT_OFF, ended_runs
from careerhub.core.secrets import KeychainKeyStore, KeyStore
from careerhub.core.settings import load_settings
from careerhub.llm.catalog import (
    PERSONAL_TASKS,
    PUBLIC_TASKS,
    can_answer,
    ollama_is_running,
    shown_route,
    with_catalog,
    without_key,
)
from careerhub.llm.cost import month_start
from careerhub.profile.readiness import current_readiness
from careerhub.web.localtime import local_stamp
from careerhub.web.source_actions import choices

MAX_RUNS = 8


@dataclass(frozen=True)
class RunView:
    """One run of a pipeline step."""

    step: str
    status: str
    started: str
    items: int
    cost: str
    problem: str | None


@dataclass(frozen=True)
class SourceView:
    """One job source and how its last fetch went."""

    name: str
    kind: str
    status: str
    health: str
    last_fetch: str | None
    source_id: int
    #: The decisions offered as buttons, as (decision, label).
    choices: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class StatusView:
    """Everything the System status tab shows."""

    runs: list[RunView] = field(default_factory=list)
    sources: list[SourceView] = field(default_factory=list)
    spent: float = 0.0
    budget: float = 0.0
    models_on: list[str] = field(default_factory=list)
    routes: list[tuple[str, str, str]] = field(default_factory=list)  # task, route, why
    #: The tasks for which some model is set up, with a key if it needs one.
    tasks_ready: frozenset[str] = frozenset()
    models_problem: str | None = None
    scoring_on: bool = False
    scoring_since: str | None = None
    missing: list[str] = field(default_factory=list)
    proposed_sources: int = 0
    merge_suggestions: int = 0
    #: Set when a night was skipped on battery: "Skipped on battery at ..., caught up at 6:40."
    catchup_note: str | None = None
    #: The newest finished nightly or midday run ("Nightly run, Dec 23, 2:14 AM"), and what it said.
    #: After a midday run, the problems of the night before it are listed too.
    last_run: str | None = None
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def spend_text(self) -> str:
        """Describe spending against the monthly budget."""
        return f"${self.spent:,.2f} of ${self.budget:,.2f} this month"


def _problems(run: RunLog) -> list[str]:
    """Return what to show for a run. A failed run always has at least its error (CH-238)."""
    if run.status == "running":  # in the list of ended runs, so it was cut off
        return [CUT_OFF]
    saved = list(run.problems or [])
    if run.status == "failed" and not any(line.startswith("run failed") for line in saved):
        saved.insert(0, f"run failed: {run.error_summary or 'no reason was recorded'}")
    if run.problems is None and run.status != "failed":
        saved.append("Not recorded: this run is from before Career Hub kept its problems.")
    return saved


def gather_status(
    session: Session,
    store: KeyStore | None = None,
    now: datetime | None = None,
    local_running: Callable[[], bool] = ollama_is_running,
) -> StatusView:
    """Collect the status of the whole system as of `now`."""
    now = now or utcnow()
    settings = load_settings()
    zone = ZoneInfo(settings.timezone)
    steps = ["nightly", "refresh"]
    cut_off = {r.id for r in ended_runs(session, steps, now) if r.status == "running"}
    runs = [
        RunView(
            r.step,
            "cut off" if r.id in cut_off else r.status,
            local_stamp(r.started_at, zone) or "",
            r.items_processed,
            f"${r.cost_usd:,.2f}",
            r.error_summary,
        )
        for r in session.scalars(
            select(RunLog).order_by(RunLog.started_at.desc(), RunLog.id.desc()).limit(MAX_RUNS)
        )
    ]
    sources = [
        SourceView(
            s.name,
            s.kind,
            s.status,
            s.health,
            local_stamp(s.last_fetched_at, zone),
            s.id,
            choices(s),
        )
        for s in session.scalars(select(Source).order_by(Source.id))
        if s.kind != "manual"
    ]
    spent = session.scalar(
        select(func.coalesce(func.sum(LLMUsage.cost_usd), 0.0)).where(
            LLMUsage.created_at >= month_start(now)
        )
    )
    models_on: list[str] = []
    routes: list[tuple[str, str, str]] = []
    tasks_ready: set[str] = set()
    models_problem: str | None = None
    try:
        keys = store or KeychainKeyStore()
        setup = with_catalog(settings, keys, local_running)
        keyless = without_key(setup.settings, keys)
        models_on = [p.name for p in setup.settings.providers if p.name not in keyless]
        for task in (*PUBLIC_TASKS, *PERSONAL_TASKS):
            routes.append((task, shown_route(setup, task, keyless), setup.reasons.get(task, "")))
            if can_answer(setup, task, keyless):
                tasks_ready.add(task)
    except Exception as error:  # the Keychain or settings may be unavailable; say so, don't fail
        models_problem = f"Models could not be read ({type(error).__name__})."
    last = next(iter(ended_runs(session, steps, now)), None)
    problems = _problems(last) if last else []
    night = next(iter(ended_runs(session, ["nightly"], now)), None)
    if last and night and last.id != night.id:  # a midday run must not hide the night's (CH-320)
        when = local_stamp(night.started_at, zone)
        problems += [f"Nightly run, {when}: {line}" for line in _problems(night)]
    readiness = current_readiness(session, settings.profile_min_skills)
    return StatusView(
        runs=runs,
        sources=sources,
        spent=float(spent or 0.0),
        budget=settings.monthly_budget_usd,
        scoring_on=readiness.on,
        scoring_since=str(readiness.since) if readiness.since else None,
        missing=list(readiness.missing),
        proposed_sources=sum(1 for s in sources if s.status == "proposed"),
        merge_suggestions=len(pending_merges(session)),
        catchup_note=catchup_note(session, zone, settings, now),
        last_run=f"{last.step.capitalize()} run, {local_stamp(last.started_at, zone)}"
        if last
        else None,
        problems=problems,
        notes=list(last.notes or []) if last else [],
        models_on=models_on,
        routes=routes,
        tasks_ready=frozenset(tasks_ready),
        models_problem=models_problem,
    )
