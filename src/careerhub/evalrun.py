"""`hub eval`: run every eval, and compare each number with the last run (CH-232).

PRD, "Evaluation and quality": one command runs everything and prints a comparison with the last
run, including cost. The evals themselves live with the code they measure; this module finds their
files, builds the router, and keeps the numbers. Nothing here changes a job, a score, or a file the
user wrote: postings run in scratch databases, and only `evals/results.json` in the data folder is
written.

A file in the data folder's `evals/` wins over the repository's made-up sample:

| Eval | Your file | Otherwise |
| --- | --- | --- |
| extraction | `extraction.yaml` | the hand-checked `extraction/real.yaml` (CH-65), else a sample |
| ranking | `ranking.yaml` (your labels) | skipped: a made-up label says nothing about your taste |
| pairs | `pairs.yaml` | the made-up pairs |
| profile | `profile.yaml` | the made-up resumes and transcripts |
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import httpx
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from careerhub.core.files import write_private
from careerhub.core.models import LLMUsage, utcnow
from careerhub.core.paths import data_dir
from careerhub.core.runlog import close_interrupted_runs, finish_run, start_run
from careerhub.core.secrets import KeyStore
from careerhub.core.settings import Settings, load_settings
from careerhub.core.storage import session_factory
from careerhub.llm import BudgetExceeded, PrivacyViolation, Router
from careerhub.llm.catalog import ollama_is_running, with_catalog
from careerhub.llm.providers import ProviderError
from careerhub.llm.setup import NoRoute, build_router, routes_for
from careerhub.modules.jobs.evals import EvalError, load_cases, run_extraction_eval
from careerhub.modules.jobs.interests import with_confirmed
from careerhub.modules.jobs.manual import without_people
from careerhub.modules.jobs.rank_evals import load_labeled, run_ranking_eval
from careerhub.modules.jobs.rank_pairs import load_pairs, run_pair_eval
from careerhub.modules.rubric_effect import MEANINGFUL_LABELS, labels_path
from careerhub.profile import evals as profile_evals
from careerhub.profile.contact_names import contact_remover
from careerhub.profile.facts import accepted_facts
from careerhub.profile.files import load_preferences, load_profile_doc
from careerhub.profile.models import HardConstraints
from careerhub.profile.rubric import load_rubric

#: The repository's own eval files (`hub` runs from a checkout; there are none if it doesn't).
REPO_EVALS = Path(__file__).resolve().parents[2] / "evals"
RESULTS_FILENAME = "results.json"
RUN_STEP = "eval"
_NO_NAME = "profile.md has no name in it, so your name could not be removed"


@dataclass
class EvalPart:
    """One eval's outcome: its report, its numbers, and whether it passed."""

    name: str
    text: str
    #: Shares (0 to 1), scores, or counts by measure, compared with the last run.
    numbers: dict[str, float] = field(default_factory=dict)
    passed: bool = True


@dataclass
class _Plan:
    """An eval that is ready to run: how many model calls it may make, and how to run it."""

    name: str
    calls: int
    #: The file it reads: a changed file makes the last run's numbers mean something else.
    file: Path
    run: Callable[[Router, Session], EvalPart]


def results_path() -> Path:
    """Return where the last run's numbers are kept (the file may not exist)."""
    return data_dir(create=False) / "evals" / RESULTS_FILENAME


def _find(mine: str, *samples: str) -> Path | None:
    """Return the user's own eval file, else the first repository file that exists."""
    own = data_dir(create=False) / "evals" / mine
    return next((p for p in (own, *(REPO_EVALS / s for s in samples)) if p.exists()), None)


def _origin(path: Path) -> str:
    """Say whether a report is about real data ("sample" files are made up)."""
    made_up = path.is_relative_to(REPO_EVALS) and path.name != "real.yaml"
    return " (made-up sample)" if made_up else ""


def _plan_extraction(settings: Settings, built: tuple[str, ...]) -> _Plan | str:
    path = _find("extraction.yaml", "extraction/real.yaml", "extraction/sample.yaml")
    if path is None:
        return "no eval file"
    if not path.is_relative_to(REPO_EVALS):  # your own file may hold pages you pasted (CH-348)
        doc = load_profile_doc()
        if doc is None or not doc.has_real_name:
            return _NO_NAME
    cases, routes = load_cases(path), routes_for(settings, "extract", built)

    def run(router: Router, session: Session) -> EvalPart:
        safe = [
            c.model_copy(
                update={
                    "text": without_people(session, c.text),
                    "title": without_people(session, c.title),
                }
            )
            for c in cases
        ]
        report = run_extraction_eval(router, safe, routes)
        numbers = {name: report.accuracy(name) for name in report.measured()}
        return EvalPart("extraction", report.summary() + _origin(path), numbers)

    return _Plan("extraction", len(cases), path, run)


def _plan_ranking(settings: Settings, built: tuple[str, ...]) -> _Plan | str:
    path = labels_path()
    if not path.exists():
        return "label some postings first (Browse, Label postings)"
    doc, rubric = load_profile_doc(), load_rubric()
    if doc is None or rubric is None:
        return "profile.md or rubric.yaml is missing"
    if not doc.has_real_name:
        return _NO_NAME
    cases = load_labeled(path)
    if not cases:
        return "label some postings first (Browse, Label postings)"
    preferences = load_preferences()
    constraints = preferences.hard_constraints if preferences else HardConstraints()
    extract, score = routes_for(settings, "extract", built), routes_for(settings, "score", built)

    def run(router: Router, session: Session) -> EvalPart:
        report = run_ranking_eval(
            session,
            router,
            cases,
            with_confirmed(session, doc),
            rubric,
            constraints,
            extract,
            score,
            preferences,
            accepted_facts(session),
        )
        numbers = {
            "great filtered out": float(len(report.great_filtered_out)),
            "no in the top places": float(len(report.no_in_top)),
            "not scored": float(len(report.unscored)),
            **{f"mean score {name}": value for name, value in report.mean_score.items()},
        }
        if report.pair_accuracy is not None:
            numbers["pairs in order"] = report.pair_accuracy
        text = report.summary()
        if len(cases) < MEANINGFUL_LABELS:
            text += f"\n  about {MEANINGFUL_LABELS} labels make these numbers mean something"
        return EvalPart("ranking", text, numbers, report.passed and not report.unscored)

    return _Plan("ranking", 2 * len(cases), path, run)


def _plan_pairs(settings: Settings, built: tuple[str, ...]) -> _Plan | str:
    path = _find("pairs.yaml", "ranking/pairs.yaml")
    doc, rubric = load_profile_doc(), load_rubric()
    if path is None:
        return "no eval file"
    if doc is None or rubric is None:
        return "profile.md or rubric.yaml is missing"
    if not doc.has_real_name:
        return _NO_NAME
    pairs, preferences = load_pairs(path), load_preferences()
    extract, score = routes_for(settings, "extract", built), routes_for(settings, "score", built)

    def run(router: Router, session: Session) -> EvalPart:
        # No hard limits: a pair tests scoring, and the user's places would filter it out.
        report = run_pair_eval(
            session,
            router,
            pairs,
            with_confirmed(session, doc),
            rubric,
            HardConstraints(),
            extract,
            score,
            preferences,
            accepted_facts(session),
        )
        numbers = {f"gap {name}": gap for name, gap in report.gaps.items() if gap is not None}
        return EvalPart("pairs", report.summary() + _origin(path), numbers, report.passed)

    return _Plan("pairs", 4 * len(pairs), path, run)


def _plan_profile(settings: Settings, built: tuple[str, ...]) -> _Plan | str:
    path = _find("profile.yaml", "profile/sample.yaml")
    if path is None:
        return "no eval file"
    doc = load_profile_doc()
    if not (doc and doc.has_real_name) and not path.is_relative_to(REPO_EVALS):
        return _NO_NAME if doc else "profile.md is missing, so your name could not be removed"
    cases, routes = profile_evals.load_cases(path), routes_for(settings, "profile_extract", built)

    def run(router: Router, session: Session) -> EvalPart:
        hide = contact_remover(session)
        report = profile_evals.run_profile_eval(router, cases, routes, doc, hide)
        text = f"Profile eval: {len(cases)} documents\n  " + report.summary().replace("\n", "\n  ")
        return EvalPart("profile", text + _origin(path), dict(report.accuracy))

    return _Plan("profile", len(cases), path, run)


#: Every eval, in the order it runs.
PLANS = {
    "extraction": _plan_extraction,
    "ranking": _plan_ranking,
    "pairs": _plan_pairs,
    "profile": _plan_profile,
}


def _fingerprint(path: Path) -> str:
    """Return a short code that changes whenever the eval file does."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


@dataclass(frozen=True)
class SavedPart:
    """One eval's numbers from an earlier run, and the fingerprint of the file they came from."""

    file: str
    numbers: dict[str, float]


def load_last_results() -> dict[str, SavedPart]:
    """Return the last run's results by eval; empty when there are none or they are unreadable."""
    try:
        saved = json.loads(results_path().read_text(encoding="utf-8"))["evals"]
        return {
            str(name): SavedPart(
                str(part["file"]), {str(k): float(v) for k, v in part["numbers"].items()}
            )
            for name, part in saved.items()
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _save_results(parts: dict[str, SavedPart], cost: float, now: datetime) -> None:
    """Keep the numbers for the next comparison. They hold measures only, no posting text."""
    path = results_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    saved = {
        "at": now.isoformat(),
        "cost_usd": cost,
        "evals": {name: asdict(part) for name, part in parts.items()},
    }
    write_private(path, json.dumps(saved, indent=2) + "\n")


_COUNTS = ("great filtered out", "no in the top places", "not scored")
#: Saved by runs before CH-340, which always counted ten places: not the same measure.
_NO_LONGER = ("no in top 10",)


def _shown(measure: str, value: float) -> str:
    """Write a number the way its measure reads: a share, a score or gap, or a count."""
    if measure.startswith(("mean score", "gap")):
        return f"{value:.1f}"
    return f"{value:.0f}" if measure in _COUNTS else f"{value:.0%}"


def compare(now: SavedPart, last: SavedPart | None) -> list[str]:
    """Return one line per measure that changed since the last run, or one saying none did."""
    if last is None:
        return ["  no earlier run to compare with"]
    if last.file != now.file:
        return ["  the eval file changed since the last run, so there is nothing to compare with"]
    changed = [
        f"  {name}: {_shown(name, last.numbers[name])} last time, {_shown(name, value)} now"
        for name, value in now.numbers.items()
        if name in last.numbers and _shown(name, last.numbers[name]) != _shown(name, value)
    ]
    changed += [
        f"  {name}: {_shown(name, value)} last time, could not be measured now"
        for name, value in last.numbers.items()
        if name not in now.numbers and name not in _NO_LONGER
    ]
    new = [
        f"  {name}: could not be measured last time, {_shown(name, value)} now"
        for name, value in now.numbers.items()
        if name not in last.numbers and not set(_NO_LONGER) & last.numbers.keys()
    ]
    return changed or new or ["  same as the last run"]


def run_evals(
    engine: Engine,
    store: KeyStore,
    ask: Callable[[str], str] = input,
    client: httpx.Client | None = None,
    local_running: Callable[[], bool] = ollama_is_running,
) -> int:
    """Run every eval that can run and print the results; 1 if any failed or none could run.

    It says how many model calls it may make and asks first, because they can cost money.
    """
    settings = with_catalog(load_settings(), store, local_running).settings
    sessions = session_factory(engine)
    setup = build_router(settings, store, sessions, client)
    for problem in setup.problems:
        print(f"Note: {problem}")
    ready: list[_Plan] = []
    failed = False
    for name, plan_for in PLANS.items():
        try:
            plan = plan_for(settings, setup.built)
        except NoRoute:
            plan = "no usable model (hub models routes)"
        except (EvalError, profile_evals.ProfileEvalError) as error:
            plan, failed = str(error), True
        if isinstance(plan, str):
            print(f"Skipped {name}: {plan}")
        else:
            ready.append(plan)
    if not ready:
        return 1
    calls = sum(plan.calls for plan in ready)
    print(f"This makes about {calls} model calls, fewer if some answers are already saved.")
    try:
        answer = ask("Run the evals? [y/N] ")
    except EOFError:  # no terminal to answer from
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        print("Nothing was run.")
        return 0
    last = load_last_results()
    results = dict(last)  # an eval that doesn't run this time keeps its earlier numbers
    with sessions() as session:
        close_interrupted_runs(session, RUN_STEP)
        run = start_run(session, RUN_STEP)
        stopped: BaseException | None = None
        cost = 0.0
        router = build_router(settings, store, sessions, client, run.id).router
        try:
            for plan in ready:
                print()
                try:
                    part = plan.run(router, session)
                except (ProviderError, BudgetExceeded, PrivacyViolation) as caught:
                    stopped = caught
                    why = caught.reason if isinstance(caught, ProviderError) else str(caught)
                    print(f"{plan.name} stopped: {why}")
                    continue
                failed = failed or not part.passed
                now = SavedPart(_fingerprint(plan.file), part.numbers)
                print(part.text)
                print("\n".join(compare(now, last.get(part.name))))
                results[part.name] = now
        except BaseException as caught:  # Ctrl-C too: keep what finished, and close the run
            stopped = caught
            raise
        finally:
            spent = select(func.sum(LLMUsage.cost_usd)).where(LLMUsage.run_id == run.id)
            cost = float(session.scalar(spent) or 0.0)
            finish_run(session, run, items_processed=len(ready), error=stopped)
            _save_results(results, cost, utcnow())
    print(f"\nCost: ${cost:.2f}")
    return 1 if failed or stopped is not None else 0
