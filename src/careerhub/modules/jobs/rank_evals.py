"""Ranking evals: does the pipeline put the user's labeled postings in a sensible order.

Each labeled posting (great, okay, no) runs through extraction, the hard filters, and scoring, in a
scratch in-memory database that never touches the user's real one. Measures (PRD, "Evaluation"):

- **Filter eval:** no posting labeled `great` is filtered out. Any drop is a failure.
- **Top-10 eval:** at most one `no` among the 10 best-scored postings (filtered-out postings rank
  last).
- **Ordering:** the share of label pairs (great over okay, great over no, okay over no) where the
  better label got the higher score, and the average score for each label.

`RankingReport.passed` is the PRD's acceptance rule: no great filtered out, and at most one `no`
in the top 10.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from careerhub.core.models import Assessment, Base, Job, Person, Source
from careerhub.core.people import names_before
from careerhub.core.yamlfile import load_yaml
from careerhub.llm import Router
from careerhub.llm.providers import ProviderError
from careerhub.llm.router import blames_request
from careerhub.llm.validated import ValidationFailed
from careerhub.modules.jobs.evals import EvalError
from careerhub.modules.jobs.extract import extract_and_save
from careerhub.modules.jobs.filters import assess_filters, prefilter
from careerhub.modules.jobs.manual import without_people
from careerhub.modules.jobs.scoring import PENALTY_SCALE, ScoringError, is_internship, score_job
from careerhub.modules.jobs.store import NormalizedJob, store_jobs
from careerhub.profile.eligibility import eligibility_from
from careerhub.profile.extract import ProfileFacts
from careerhub.profile.facts import education_in
from careerhub.profile.models import HardConstraints, Preferences, ProfileDoc
from careerhub.profile.rubric import Rubric

Label = Literal["great", "okay", "no"]
_RANK = {"great": 2, "okay": 1, "no": 0}
TOP_N = 10


class LabeledPosting(BaseModel):
    """A posting and the user's judgment of it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    company: str
    title: str
    location: str | None = None
    text: str
    label: Label
    reason: str

    @field_validator("label", mode="before")
    @classmethod
    def _yaml_booleans(cls, value: object) -> object:
        """Read an unquoted `no` (which YAML turns into False) as the word "no"."""
        return "no" if value is False else value


class _File(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cases: list[LabeledPosting]


@dataclass
class RankingReport:
    """Results of one ranking eval run."""

    total: int = 0
    great_filtered_out: list[str] = field(default_factory=list)
    no_in_top: list[str] = field(default_factory=list)
    top: int = TOP_N  # how many places were looked at
    unscored: list[str] = field(default_factory=list)
    pair_accuracy: float | None = None
    mean_score: dict[str, float] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        """The PRD's rule: no `great` filtered out and at most one `no` in the top 10.

        With fewer than ten good postings only that many places count, or no rubric could pass.
        With one good posting, it must come first.
        """
        return not self.great_filtered_out and len(self.no_in_top) <= min(1, self.top - 1)

    def summary(self) -> str:
        """Render the report as plain text."""
        pairs = "n/a" if self.pair_accuracy is None else f"{self.pair_accuracy:.0%}"
        verdict = "FAIL" if not self.passed else "INCOMPLETE" if self.unscored else "PASS"
        lines = [
            f"Ranking eval: {self.total} postings, {verdict}",
            f"  great postings filtered out: {len(self.great_filtered_out)}"
            f" {self.great_filtered_out or ''}".rstrip(),
            f"  'no' postings in the top {self.top}: {len(self.no_in_top)}"
            f" {self.no_in_top or ''}".rstrip(),
            f"  label pairs in the right order: {pairs}",
        ]
        lines += [
            f"  mean score for {name}: {score:.1f}" for name, score in self.mean_score.items()
        ]
        if self.unscored:
            lines.append(f"  could not be scored: {self.unscored}")
        return "\n".join(lines)


def load_labeled(path: Path) -> list[LabeledPosting]:
    """Read a ranking-eval file. Raises `EvalError` if it is missing or malformed."""
    if not path.exists():
        raise EvalError(f"{path} does not exist.")
    try:
        cases = _File.model_validate(load_yaml(path.read_text(encoding="utf-8"))).cases
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise EvalError(
            f"{path.name} is not a valid ranking eval file ({type(error).__name__})."
        ) from None
    require_unique_ids(path, [case.id for case in cases])
    return cases


def require_unique_ids(path: Path, ids: Sequence[str]) -> None:
    """Raise `EvalError` if an id is used twice: both cases would be scored as one posting."""
    repeated = sorted({name for name in ids if ids.count(name) > 1})
    if repeated:
        raise EvalError(f"{path.name} uses an id more than once: {', '.join(repeated)}.")


def people_in(known: Session) -> list[Person]:
    """Return the user's contacts, names only, to add to an eval's scratch database.

    One saved under another name before is there under both, as for `contact_remover` (CH-363).
    """
    saved = known.execute(select(Person.full_name, Person.notes)).all()
    names = [name for full, notes in saved for name in (full, *names_before(notes))]
    return [Person(full_name=name) for name in names]


def run_ranking_eval(
    known: Session,
    router: Router,
    cases: Sequence[LabeledPosting],
    doc: ProfileDoc,
    rubric: Rubric,
    constraints: HardConstraints,
    extract_routes: Sequence[str],
    score_routes: Sequence[str],
    preferences: Preferences | None = None,
    facts: ProfileFacts | None = None,
) -> RankingReport:
    """Run every labeled posting through extraction, filters, and scoring, then measure.

    With the user's `preferences` and accepted `facts` it is what the nightly run does: work
    authorization, degree and company aliases count too (CH-318).

    `known` is the user's own database: the scratch one the eval runs in has no contacts, so their
    names are taken from there, and removed from the postings, the profile and the rubric (CH-324).
    """
    engine = create_engine("sqlite://")  # in memory: this data never reaches the user's database
    Base.metadata.create_all(engine)
    report = RankingReport(total=len(cases))
    with Session(engine) as session:
        source = Source(kind="eval", name="eval", url="eval://ranking", status="approved")
        session.add_all([source, *people_in(known)])
        session.commit()
        store_jobs(
            session,
            source,
            [
                NormalizedJob(
                    c.company,
                    c.id,
                    without_people(known, c.title),
                    f"eval://{c.id}",
                    c.location,
                    without_people(known, c.text),
                )
                for c in cases
            ],
        )
        scores: dict[str, float | None] = {}
        for case in cases:
            job = session.scalars(select(Job).where(Job.external_id == case.id)).one()
            scores[case.id] = _run_one(
                session,
                router,
                job,
                doc,
                rubric,
                constraints,
                extract_routes,
                score_routes,
                preferences,
                facts,
            )
            assessment = session.scalars(
                select(Assessment).where(Assessment.job_id == job.id)
            ).one()
            if case.label == "great" and not assessment.filter_passed:
                report.great_filtered_out.append(case.id)
            if assessment.filter_passed and scores[case.id] is None:
                report.unscored.append(case.id)
    _measure(report, cases, scores)
    return report


def _run_one(
    session: Session,
    router: Router,
    job: Job,
    doc: ProfileDoc,
    rubric: Rubric,
    constraints: HardConstraints,
    extract_routes: Sequence[str],
    score_routes: Sequence[str],
    preferences: Preferences | None = None,
    facts: ProfileFacts | None = None,
) -> float | None:
    """Run one job through the pipeline; return its score, or None if filtered or unscorable."""
    aliases = preferences.alias_keys() if preferences else {}
    if prefilter(session, job, constraints, aliases) is not None:
        return None  # the nightly run hides it before a model reads it (CH-346)
    try:
        extract_and_save(session, router, job, extract_routes)
    except (ValidationFailed, ProviderError) as error:
        if isinstance(error, ProviderError) and not blames_request(error):
            raise  # the model is down, which says nothing about this posting
        # filters and scoring still work without extracted fields
    me = eligibility_from(doc, preferences, education_in(facts))
    assessment = assess_filters(session, job, constraints, me, aliases)
    if not assessment.filter_passed:
        return None
    try:
        score_job(session, router, job, doc, rubric, score_routes, preferences, None, facts)
    except (ValidationFailed, ScoringError):
        return None
    except ProviderError as error:
        if not blames_request(error):
            raise
        return None
    if assessment.fit_score is None:
        return None
    # As Today orders them (CH-359): an internship may rank lower, by the user's own setting.
    lower = preferences.internship_rank_penalty * PENALTY_SCALE if preferences else 0.0
    return assessment.fit_score - (lower if is_internship(job) else 0.0)


def _measure(
    report: RankingReport, cases: Sequence[LabeledPosting], scores: dict[str, float | None]
) -> None:
    """Fill in the top-10, pair-ordering, and mean-score measures.

    A posting that could not be scored (the model's answer failed) is left out of the pairs: it says
    nothing about the rubric (CH-282). One the filters removed counts as last, because it is. With
    equal scores the worse label goes first: the file's order must not decide (CH-345).
    """
    ranked = sorted(
        cases, key=lambda c: (scores[c.id] is None, -(scores[c.id] or 0.0), _RANK[c.label])
    )
    good = sum(case.label != "no" for case in cases)
    report.top = min(TOP_N, good) or TOP_N
    top = [c for c in ranked[: report.top] if scores[c.id] is not None]
    report.no_in_top = [c.id for c in top if c.label == "no"]
    right = total = 0
    counted = [case for case in cases if case.id not in report.unscored]
    for a, b in combinations(counted, 2):
        if a.label == b.label:
            continue
        better, worse = (a, b) if _RANK[a.label] > _RANK[b.label] else (b, a)
        total += 1
        sb, sw = scores[better.id], scores[worse.id]
        # Not 0 for a missing one: an internship's penalty can take its score below that (CH-361).
        right += sb is not None and (sw is None or sb > sw)
    report.pair_accuracy = right / total if total else None
    for label in ("great", "okay", "no"):
        values = [s for c in cases if c.label == label and (s := scores[c.id]) is not None]
        if values:
            report.mean_score[label] = sum(values) / len(values)
