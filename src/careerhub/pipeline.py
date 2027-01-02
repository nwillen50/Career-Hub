"""The nightly run: ingest, understand, prioritize, write the shortlist, back up (steps 4 to 6).

`run_nightly` does each stage for everything that needs it and keeps going when one piece fails:

- a source that can't be fetched is recorded and the others still run;
- a job whose extraction or scoring fails is counted and skipped;
- when the monthly budget is reached, model work stops but the page is still written;
- missing profile files or model routes skip the stages that need them and say so.

`run_refresh` is the light midday version (CH-165): ingest, understand with free or local models
only, and filter, then rewrite the shortlist page. It never scores, tailors, reads profile files
for facts, or backs up, and it is recorded as step `refresh`.

The run is recorded in `run_log` (step `nightly`). It is marked **failed**, which the shortlist page
shows, only when nothing useful could be done: every approved source failed, or the page could
not be written. Smaller problems are returned in `NightlyReport.problems` (type names and counts,
never posting or profile text). The run only reads public feeds and writes local files; it never
sends or submits anything.
"""

from __future__ import annotations

import logging
import time
import traceback
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import Engine, inspect, select
from sqlalchemy.orm import Session

from careerhub.core.backup import BackupExistsError, backup_database
from careerhub.core.companies import names_of
from careerhub.core.models import Job, RunLog, utcnow
from careerhub.core.names import company_key
from careerhub.core.runlock import only_run
from careerhub.core.runlog import close_interrupted_runs, finish_run, save_messages, start_run
from careerhub.core.secrets import KeyStore
from careerhub.core.settings import Settings, SettingsError, load_settings
from careerhub.core.storage import StorageError, session_factory, storage_problem
from careerhub.llm import BudgetExceeded, PrivacyViolation
from careerhub.llm.cache import ResponseCache
from careerhub.llm.catalog import PERSONAL_TASKS, ollama_is_running, with_catalog
from careerhub.llm.providers import ProviderError
from careerhub.llm.router import DailyLimitReached
from careerhub.llm.setup import (
    NoRoute,
    RouterSetup,
    build_router,
    refused_routes,
    routes_for,
)
from careerhub.llm.validated import ValidationFailed
from careerhub.modules.jobs import (
    FetchError,
    SourceNotApproved,
    approved_sources,
)
from careerhub.modules.jobs.adapters import ADAPTERS
from careerhub.modules.jobs.applications import mark_ghosted
from careerhub.modules.jobs.explore import pick_for
from careerhub.modules.jobs.extract import extract_and_save, repair_deadline
from careerhub.modules.jobs.filters import assess_filters, prefilter
from careerhub.modules.jobs.interests import with_confirmed
from careerhub.modules.jobs.manual import PASTED, clean_pasted_again
from careerhub.modules.jobs.scoring import (
    ScoringError,
    profile_snapshot,
    score_job,
)
from careerhub.modules.jobs.store import only_visible_copies
from careerhub.modules.jobs.tailoring import tailor_job
from careerhub.modules.jobs.targets import TargetsError, load_targets
from careerhub.modules.jobs.todo import jobs_to_prepare
from careerhub.modules.jobs.tries import Postponed, limited_document_tries
from careerhub.profile.changes import check
from careerhub.profile.eligibility import Eligibility, eligibility_from
from careerhub.profile.extract import EducationFact, file_sha256
from careerhub.profile.extract import extract_and_save as extract_profile_and_save
from careerhub.profile.facts import accepted_facts, education_in
from careerhub.profile.files import (
    ProfileFileError,
    load_preferences,
    load_profile_doc,
    preferences_path,
)
from careerhub.profile.inputs import find_resume, find_transcript
from careerhub.profile.models import HardConstraints, Preferences, ProfileDoc
from careerhub.profile.readiness import current_readiness
from careerhub.profile.rubric import load_rubric
from careerhub.web.shortlist import MAX_JOBS, write_shortlist

_LOG = logging.getLogger("careerhub.nightly")
#: How often, and for how many seconds, a night waits for the first job board to answer.
OFFLINE_PAUSES, OFFLINE_WAIT = 10, 30.0


@dataclass
class NightlyReport:
    """What a nightly run did. `problems` holds one short line per thing that went wrong."""

    sources_ok: int = 0
    sources_failed: int = 0
    new_jobs: int = 0
    extracted: int = 0
    filtered_out: int = 0
    scored: int = 0
    tailored: int = 0
    profile_facts: int = 0
    problems: list[str] = field(default_factory=list)
    #: Things that happened on purpose that the user should see, e.g. "Acme: all 7 jobs closed".
    notes: list[str] = field(default_factory=list)
    cache_pruned: int = 0
    #: What no job could be ("read" or "scored"), because every model refused the user's key.
    turned_away: str | None = None
    shortlist_path: str | None = None

    def summary(self) -> str:
        """Render the report as plain text."""
        lines = [
            f"Sources: {self.sources_ok} fetched, {self.sources_failed} failed. "
            f"{self.new_jobs} new jobs.",
            f"Understood {self.extracted}, filtered out {self.filtered_out}, scored {self.scored}, "
            f"tailored {self.tailored}.",
        ]
        if self.profile_facts:
            lines.append(
                f"Read {self.profile_facts} profile documents: facts are waiting for review."
            )
        if self.cache_pruned:
            lines.append(f"Removed {self.cache_pruned} expired saved answers.")
        if self.shortlist_path:
            lines.append(f"Shortlist: {self.shortlist_path}")
        lines += [f"Note: {note}" for note in self.notes]
        lines += [f"Problem: {problem}" for problem in self.problems]
        return "\n".join(lines)


class ModelsRefused(Exception):
    """Every model that reads or scores jobs refused the key, the account or the model's name."""


def _reason(error: Exception) -> str:
    """Name an error for the summary; a problem in a file the user edits is told in full.

    `SettingsError` and `ProfileFileError` messages hold field names and rules, never values.
    """
    if isinstance(error, SettingsError | ProfileFileError | StorageError):
        return f"{type(error).__name__}: {error}"
    return type(error).__name__


def _describe(error: Exception) -> str:
    """Name an error and the line that raised it. Never its message, which may quote a posting."""
    last = traceback.extract_tb(error.__traceback__)[-1:]
    where = f" at {Path(last[0].filename).name}:{last[0].lineno}" if last else ""
    return f"{type(error).__name__}{where}"


def run_nightly(
    engine: Engine,
    store: KeyStore,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
    now: datetime | None = None,
) -> NightlyReport:
    """Run the whole pipeline once and record it.

    Returns the report; a problem in one source or job never raises. Raises `RunInProgress`, having
    done nothing, if another run is working.
    """
    with only_run():
        return _execute("nightly", engine, store, settings, client, now, light=False)


def run_refresh(
    engine: Engine,
    store: KeyStore,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
    now: datetime | None = None,
) -> NightlyReport:
    """Run the light midday refresh once and record it (step `refresh`).

    Fetches sources, understands new postings with free or local models only, filters, and
    rewrites the shortlist page. No scoring, tailoring or backup, and no paid model calls. Raises
    `RunInProgress`, having done nothing, if another run is working.
    """
    with only_run("refresh"):
        return _execute("refresh", engine, store, settings, client, now, light=True)


def _execute(
    step: str,
    engine: Engine,
    store: KeyStore,
    settings: Settings | None,
    client: httpx.Client | None,
    now: datetime | None,
    light: bool,
) -> NightlyReport:
    """Shared body of `run_nightly` and `run_refresh`."""
    broken: SettingsError | None = None
    try:
        settings = settings or load_settings()
    except SettingsError as caught:  # still record the failed run and make the backup (CH-229)
        # Keep every backup: we can't tell how many the user asked for.
        broken, settings = caught, Settings(backup_keep=365)
    sessions = session_factory(engine)
    report = NightlyReport()
    with sessions() as session:
        interrupted = close_interrupted_runs(session, step)
        if interrupted:
            report.notes.append(f"an earlier run was interrupted ({interrupted}x); marked failed")
        run = start_run(session, step)
        error: BaseException | None = None
        try:
            if broken is not None:
                raise broken
            _run(session, engine, store, settings, client, report, run.id, light)
            if report.sources_failed and not report.sources_ok:
                raise FetchError("every approved source failed")
            if report.turned_away and not light:
                raise ModelsRefused(f"no job could be {report.turned_away}")
        except Exception as caught:
            error = problem = storage_problem(caught) or caught
            run = _after_an_error(session, engine, run, error)
            _LOG.warning("the run failed: %s", _describe(caught))
            report.problems.append(f"run failed: {_reason(problem)}")
        finish_run(session, run, items_processed=report.scored, error=error)
        save_messages(session, run, report.problems, report.notes)
        # The page and backup come after the run is recorded, so the page shows this run's
        # outcome (and its finish time) and the backup includes the run log.
        try:
            report.shortlist_path = str(write_shortlist(session, now or utcnow()))
        except Exception as caught:  # a full disk or a typo in a file; the backup must still run
            problem = storage_problem(caught) or caught
            run = _after_an_error(session, engine, run, problem)
            _LOG.warning("the shortlist page was not written: %s", _describe(caught))
            why = _reason(problem)
            if isinstance(problem, OSError):
                why = str(problem.errno)
            report.problems.append(f"run failed: the shortlist page could not be written ({why})")
            # The page is the run's result, so the icon and System status must show the failure.
            finish_run(session, run, items_processed=report.scored, error=error or problem)
        if not light and not _backup(engine, settings, report):
            # The connection may refuse every write now, and the failed backup must be saved.
            run = _after_an_error(session, engine, run, None)
        save_messages(
            session, run, report.problems, report.notes
        )  # with any from the page or backup
    return report


def _after_an_error(
    session: Session, engine: Engine, run: RunLog, error: BaseException | None
) -> RunLog:
    """Make the session usable again after a failed write, and return the run's row in it.

    Once SQLite has met a damaged page, that connection refuses every write. The night's result was
    never saved, so a night without a backup looked like a good one (CH-378).
    """
    if error is not None and not isinstance(error, StorageError):
        session.rollback()
        return run
    key = inspect(run).identity  # reading run.id would ask the database
    session.invalidate()
    engine.dispose()
    return session.get_one(RunLog, key)


def _run(
    session: Session,
    engine: Engine,
    store: KeyStore,
    settings: Settings,
    client: httpx.Client | None,
    report: NightlyReport,
    run_id: int,
    light: bool = False,
) -> None:
    sessions = session_factory(engine)
    settings = with_catalog(settings, store, lambda: ollama_is_running(client)).settings
    if not light:
        report.cache_pruned = ResponseCache(sessions, settings.cache_ttl_days).prune()
    setup = build_router(settings, store, sessions, client, run_id)
    # Nobody is waiting at night. What a midday refresh can't read, the night does.
    setup.router.patient = not light
    report.problems += [f"provider: {p}" for p in setup.problems]
    preferences = load_preferences()
    if preferences is not None and not preferences_path().stat().st_size:
        report.problems.append(
            "preferences.yaml is empty (0 bytes), so none of your rules hides a job. If you didn't "
            "empty it, fill in your rules again on the Profile page"
        )
    aliases = preferences.alias_keys() if preferences else {}
    waiting = deque(s for s in approved_sources(session) if s.kind in ADAPTERS)
    pauses = 0
    while waiting:
        source = waiting.popleft()
        try:
            result = ADAPTERS[source.kind](session, source, client, aliases)
            report.sources_ok += 1
            report.new_jobs += result.new
            if result.note:
                report.notes.append(result.note)
        except (FetchError, SourceNotApproved) as caught:
            passing = isinstance(caught, FetchError) and caught.retryable
            if passing and not light and not report.sources_ok and pauses < OFFLINE_PAUSES:
                # Nothing has answered yet: the Mac just woke, and may not be online (CH-323).
                pauses += 1
                time.sleep(OFFLINE_WAIT)
                waiting.append(source)
                continue
            report.sources_failed += 1
            report.problems.append(f"source {source.name} failed: {type(caught).__name__}")
        except Exception as caught:  # a surprise in one source must not cost the others (CH-229)
            if storage_problem(caught):  # no board is to blame
                raise
            session.rollback()
            _LOG.warning("source %d failed unexpectedly: %s", source.id, _describe(caught))
            source.health = "failing"
            session.commit()
            report.sources_failed += 1
            report.problems.append(f"source {source.name} failed: {type(caught).__name__}")
    if not report.sources_ok and not report.sources_failed:
        report.notes.append("no job source is approved yet; approve one on System status")
    try:
        clean_pasted_again(session)
    except ProfileFileError:
        session.rollback()  # the same mistake ends the run below, once the boards are saved
    ghosted = mark_ghosted(session, settings.ghost_after_days)
    if ghosted:
        report.notes.append(
            f"{ghosted} applications had no news for {settings.ghost_after_days} days and are "
            "now marked Ghosted (change the status to undo)"
        )
    jobs = list(
        session.scalars(
            only_visible_copies(select(Job).where(Job.status != "closed")).order_by(Job.id)
        )
    )
    try:
        followed = {company_key(t.name, aliases) for t in load_targets() if t.enabled}
    except TargetsError as error:
        followed = set()
        report.problems.append(f"companies you follow are not read first: {error}")
    jobs = extraction_order(jobs, followed, aliases)
    _understand_and_rank(session, setup, settings, jobs, report, light)
    for note, count in Counter(setup.router.skipped).items():
        report.problems.append(f"fell back past a model ({note}, {count}x)")


def extraction_order(jobs: list[Job], targets: set[str], aliases: dict[str, str]) -> list[Job]:
    """Put jobs at target companies first, then the newest first, so a capped night reads the best.

    CH-216: a night that hits a provider's daily limit stops partway through this order.
    """
    return sorted(
        jobs,
        key=lambda j: (
            not targets & {company_key(j.company.name, aliases), *names_of(j.company)},
            -j.first_seen_at.timestamp(),
            j.id,
        ),
    )


def _costs_nothing(settings: Settings, name: str) -> bool:
    """Say whether provider `name` is local or has zero prices (so the refresh may use it).

    Extraction reads public job postings (PUBLIC tier), so a free tier that trains on data is
    acceptable here; personal data never reaches it (the router refuses that).
    """
    for provider in settings.providers:
        if provider.name == name:
            return provider.kind == "local" or (
                provider.input_per_mtok == 0 and provider.output_per_mtok == 0
            )
    return False


def _backup(engine: Engine, settings: Settings, report: NightlyReport) -> bool:
    """Make the night's backup; return False if it failed."""
    try:
        backup_database(engine, keep=settings.backup_keep)
    except BackupExistsError:
        pass  # another run made one in this very second
    except Exception as caught:  # a failed backup must not hide the rest of the run
        report.problems.append(f"backup failed: {_reason(storage_problem(caught) or caught)}")
        return False
    return True


def _understand_and_rank(
    session: Session,
    setup: RouterSetup,
    settings: Settings,
    jobs: list[Job],
    report: NightlyReport,
    light: bool = False,
) -> None:
    doc = load_profile_doc()
    no_scoring = "profile.md or rubric.yaml is missing"
    try:
        rubric = load_rubric()
    except ProfileFileError as error:  # reading and filtering don't need it (CH-286)
        rubric, no_scoring = None, str(error)
    if doc is not None:
        doc = with_confirmed(session, doc)
    preferences = load_preferences()
    constraints = preferences.hard_constraints if preferences else HardConstraints()
    aliases = preferences.alias_keys() if preferences else {}
    eligibility = (
        eligibility_from(doc, preferences, _accepted_education(session)) if doc else Eligibility()
    )
    unnamed = doc is None or not doc.has_real_name
    if doc is not None and unnamed:
        # The name is removed from everything a model reads. With none to look for, the resume
        # would be sent with it, so nothing about the user is sent (CH-319).
        doc, no_scoring = None, "put your own name in profile.md, so no model sees it"
    if not light and (doc is None or rubric is None) and current_readiness(session).on:
        report.problems.append(f"scoring skipped: {no_scoring}")
    try:
        extract_routes = routes_for(settings, "extract", setup.built)
        if light:
            extract_routes = [r for r in extract_routes if _costs_nothing(settings, r)]
            if not extract_routes:
                report.notes.append("no free or local model for 'extract', so nothing new was read")
    except NoRoute:
        extract_routes = []
        report.problems.append("understanding skipped: no usable model for 'extract'")
    try:
        score_routes = [] if light else routes_for(settings, "score", setup.built)
    except NoRoute:
        score_routes = []
        report.problems.append("scoring skipped: no usable model for 'score'")
    refused = {name for task in PERSONAL_TASKS for name in refused_routes(settings, task)}
    if refused and not light:
        report.notes.append(
            "not used for personal tasks, as it may train on your data: "
            f"{', '.join(sorted(refused))} (if it does not, set trains_on_data to false for it "
            "in settings.json)"
        )
    readiness = current_readiness(session, settings.profile_min_skills)
    if not readiness.on and not light:
        # Ingesting, understanding and filtering are cheap, so they run; scoring and tailoring wait.
        score_routes = []
        report.notes.append(
            "scoring starts when your profile is ready (hub profile ready); missing: "
            + "; ".join(readiness.missing)
            if readiness.missing
            else "scoring is off, and nothing is missing: run hub profile ready to switch it on"
        )
    # Reading and scoring can use different models, and only a model that costs money is paused.
    paused: set[str] = set()
    step = "reading"
    asked: Counter[str] = Counter()  # how often no model could answer, by step
    failures = postponed = tomorrow = unread_pages = 0
    # A refresh scores nothing, so it must not use up the reason to score again (CH-285).
    scoring = readiness.on and not light
    epoch = profile_epoch(session, settings, doc, preferences) if scoring else None
    for job in jobs:
        step = "reading"
        try:
            unread = not job.structured_fields.get("fields")
            if unread and prefilter(session, job, constraints, aliases):
                report.filtered_out += 1  # ruled out by title, company or place; no model needed
                continue
            # A page you pasted while signed in shows your name, which can't be removed until it is
            # known. Reading it would send the name to a model that may train on it (CH-348).
            waits = unnamed and job.raw_payload == PASTED
            if not unread:  # a first round that has passed needs no model to be seen (CH-373)
                repair_deadline(session, job)
            if waits and extract_routes and not job.structured_fields.get("fields"):
                unread_pages += 1
            try:
                if (
                    extract_routes
                    and not waits
                    and "reading" not in paused
                    and extract_and_save(session, setup.router, job, extract_routes)
                ):
                    report.extracted += 1
            except (ValidationFailed, ProviderError, BudgetExceeded):
                # An edited posting could not be read again. Its last facts are still saved, so
                # apply today's rules to them rather than keep an old result (CH-228).
                if (
                    job.structured_fields.get("fields")
                    and not assess_filters(
                        session, job, constraints, eligibility, aliases
                    ).filter_passed
                ):
                    report.filtered_out += 1
                raise
            if not job.structured_fields.get("fields"):
                # Its listed place alone rules nothing out that `prefilter` let through: the posting
                # may say more. It waits until a model can read it (CH-349).
                continue
            assessment = assess_filters(session, job, constraints, eligibility, aliases)
            if not assessment.filter_passed:
                report.filtered_out += 1
                continue
            step = "scoring"
            if (
                doc
                and rubric
                and score_routes
                and "scoring" not in paused
                and score_job(
                    session, setup.router, job, doc, rubric, score_routes, preferences, epoch
                )
            ):
                report.scored += 1
        except BudgetExceeded as over:
            routes = extract_routes if step == "reading" else score_routes
            if any(_costs_nothing(settings, route) for route in routes):
                if over.limit_reached_too:
                    tomorrow += 1
                else:  # the free model failed this once; it can still do the next job
                    failures += 1
                continue
            paused.add(step)
            report.problems.append(f"monthly budget reached: {step} paused")
        except PrivacyViolation:
            # the other step may use a model that is allowed (CH-286)
            paused.add(step)
            task = "extract" if step == "reading" else "score"
            report.problems.append(
                f"{step} skipped: a {task!r} provider may not see this data; check model_routes"
            )
        except DailyLimitReached:  # nothing went wrong with the job (CH-320)
            tomorrow += 1
        except (ValidationFailed, ScoringError, ProviderError):
            asked[step] += 1
            failures += 1
        except Postponed:
            postponed += 1
        except Exception as caught:  # one job's surprise must not cost the rest (CH-229)
            if storage_problem(
                caught
            ):  # every other call would be paid for, and not saved (CH-378)
                raise
            session.rollback()
            _LOG.warning("job %d failed unexpectedly: %s", job.id, _describe(caught))
            failures += 1
    # A night in which every model turned us away looked like any other (CH-353).
    for step, routes, done in (
        ("reading", extract_routes, report.extracted),
        ("scoring", score_routes, report.scored),
    ):
        if asked[step] and not done and setup.router.turned_away.issuperset(routes):
            report.turned_away = "read" if step == "reading" else "scored"
            report.problems.append(
                f"no job could be {report.turned_away}: every model refused the request over "
                "its key, its account or its name (hub models check says which)"
            )
            break
    if unread_pages:
        report.notes.append(
            f"{unread_pages} jobs you pasted wait until your own name is in profile.md, "
            "so it can be removed from them"
        )
    if failures:
        report.problems.append(f"{failures} jobs could not be understood or scored")
    if tomorrow:
        # The quota starts again at midnight Pacific, which is after a night at 02:00 in the East.
        when = "a later run" if light else "tomorrow"
        report.notes.append(f"{tomorrow} jobs wait for {when}: a model's daily limit was reached")
    if postponed:
        report.problems.append(
            f"{postponed} jobs could not be scored on several nights; each is tried again "
            "within a week, or once its posting or your profile changes"
        )
    if jobs and report.filtered_out == len(jobs):
        report.notes.append(
            f"your filters removed all {len(jobs)} open jobs; Browse can show each with its reason"
        )
    if light:
        return
    if doc is not None:
        _extract_profile_facts(session, setup, settings, doc, report)
    if doc is not None and readiness.on:
        _tailor_top_jobs(session, setup, settings, doc, report, epoch)
    pick_for(
        session,
        utcnow().astimezone(ZoneInfo(settings.timezone)).date(),
        doc.interests if doc else [],
        settings.exploration_picks,
        settings.score_tier_mid,
    )


def _extract_profile_facts(
    session: Session,
    setup: RouterSetup,
    settings: Settings,
    doc: ProfileDoc,
    report: NightlyReport,
) -> None:
    """Read a new or changed resume and transcript into pending facts (needs a route).

    Optional: with no 'profile_extract' route this does nothing and says nothing.
    """
    try:
        routes = routes_for(settings, "profile_extract", setup.built)
    except NoRoute:
        return
    resume, _ = find_resume()
    transcript, _ = find_transcript()
    files = [("resume", resume.main if resume else None), ("transcript", transcript)]
    for kind, path in files:
        if path is None:
            continue
        try:
            with limited_document_tries(kind, file_sha256(path), setup.router.models(routes)):
                if extract_profile_and_save(session, setup.router, kind, path, doc, routes):  # type: ignore[arg-type]
                    report.profile_facts += 1
        except Postponed:
            report.problems.append(
                f"the {kind} could not be read on several nights; it is tried again within a week, "
                "or once the file changes"
            )
        except BudgetExceeded:
            if any(_costs_nothing(settings, route) for route in routes):
                report.problems.append(f"the {kind} could not be read into facts")
                continue  # the free model failed this once (CH-328)
            report.problems.append("monthly budget reached: profile reading paused")
            return
        except PrivacyViolation:
            report.problems.append("profile reading skipped: a provider may not see Personal data")
            return
        except (ValidationFailed, ProviderError):
            report.problems.append(f"the {kind} could not be read into facts")


def profile_epoch(
    session: Session, settings: Settings, doc: ProfileDoc | None, preferences: Preferences | None
) -> int | None:
    """Return the number scoring and tailoring use for "the profile", raising it on a real change.

    None when there is no profile yet. See `profile/changes.py` for what counts as a change.
    """
    if doc is None:
        return None
    try:
        rubric = load_rubric()
    except ProfileFileError:
        rubric = None  # reported where the rubric is used; the profile can still be compared
    current = profile_snapshot(doc, accepted_facts(session), preferences, rubric)
    return check(
        current, settings.score_typo_distance, settings.score_free_text_change_percent
    ).epoch


def _accepted_education(session: Session) -> list[EducationFact]:
    """Return the education entries from the user's accepted resume and transcript facts."""
    return education_in(accepted_facts(session))


def _tailor_top_jobs(
    session: Session,
    setup: RouterSetup,
    settings: Settings,
    doc: ProfileDoc,
    report: NightlyReport,
    epoch: int | None = None,
) -> None:
    """Write tailoring notes for the jobs the user chose and the ones on Today.

    Optional: with no 'tailor' route configured this does nothing and says nothing. It also needs a
    resume.
    """
    try:
        routes = routes_for(settings, "tailor", setup.built)
    except NoRoute:
        return
    resume, _ = find_resume()
    if resume is None:
        report.problems.append("tailoring skipped: no resume found in inputs/resume")
        return
    source = resume.read().text
    if not source:
        report.problems.append("tailoring skipped: the resume could not be read (hub profile show)")
        return
    failures = 0
    for job, _assessment in jobs_to_prepare(session, MAX_JOBS):
        try:
            if tailor_job(session, setup.router, job, doc, source, routes, epoch):
                report.tailored += 1
        except BudgetExceeded:
            if any(_costs_nothing(settings, route) for route in routes):
                failures += 1  # the free model failed this once; it can still do the next job
                continue
            report.problems.append("monthly budget reached: tailoring paused")
            return
        except PrivacyViolation:
            report.problems.append(
                "tailoring skipped: a 'tailor' provider may not see Personal data"
            )
            return
        except (ValidationFailed, ProviderError):
            failures += 1
        except Postponed:
            continue  # said on the nights it failed
        except Exception as caught:
            if storage_problem(caught):
                raise
            session.rollback()
            _LOG.warning("tailoring job %d failed unexpectedly: %s", job.id, _describe(caught))
            failures += 1
    if failures:
        report.problems.append(f"{failures} jobs could not be tailored")
