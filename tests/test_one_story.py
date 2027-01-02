"""Answers, evals and Today tell one story (CH-359). Made-up data, fake models."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Company, Job, Source, utcnow
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import LLMRequest, LLMResponse, Router
from careerhub.llm.fake import FakeProvider
from careerhub.llm.provider import Destination
from careerhub.modules.conversation import ask, build_context
from careerhub.modules.jobs.filters import assess_filters, prefilter
from careerhub.modules.jobs.labeling import labels_path, save_label
from careerhub.modules.jobs.rank_evals import LabeledPosting, load_labeled, run_ranking_eval
from careerhub.modules.jobs.scoring import current_rank_adjustments, ranked_jobs
from careerhub.modules.jobs.sources import disable_source
from careerhub.modules.jobs.store import NormalizedJob, store_jobs
from careerhub.modules.proposals import RubricChange, accept
from careerhub.modules.rubric_proposals import propose_rubric_change
from careerhub.profile.files import load_preferences, preferences_path
from careerhub.profile.models import HardConstraints, ProfileDoc
from careerhub.profile.rubric import load_rubric, rubric_path
from careerhub.web.app import create_app

ORIGIN = {
    "origin": "http://127.0.0.1:8765",
    "content-type": "application/x-www-form-urlencoded",
}
RUBRIC = "version: 1\ncriteria:\n  - {name: field, weight: 1, description: Right field.}\n"
DOC = ProfileDoc(name="Robin Sample", skills=["Python"])


class Scripted:
    """Reads every posting as `level` (by title) and scores it by title with `rate`."""

    name = "m"
    model = "m-1"
    destination = Destination.LOCAL
    trains_on_data = False

    def __init__(self, rate: Any, levels: dict[str, str] | None = None) -> None:
        self.rate, self.levels = rate, levels or {}

    def complete(self, request: LLMRequest) -> LLMResponse:
        prompt = request.prompt
        if "extract structured facts" in prompt:
            level = next((v for t, v in self.levels.items() if t in prompt), "unknown")
            return LLMResponse(text=json.dumps({"level": level}), provider="m", model="m-1")
        names = re.findall(r"^- (.+?) \(weight", prompt, re.MULTILINE)
        score = self.rate(prompt, names)
        rated = [{"name": n, "score": score, "reason": "r"} for n in names]
        answer = {"criteria": rated, "explanation": "ok"}
        return LLMResponse(text=json.dumps(answer), provider="m", model="m-1")


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile" / "profile.md").write_text("---\nname: Robin Sample\n---\n")
    rubric_path().write_text(RUBRIC, encoding="utf-8")
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    with session_factory(engine)() as opened:
        yield opened


def scored(session: Session, n: int, title: str, score: float, **facts: Any) -> Job:
    source = session.query(Source).first() or Source(
        kind="greenhouse", name="s", url="u", status="approved"
    )
    firm = Company(name=f"Firm {n}", name_key=f"firm {n}")
    session.add_all([source, firm])
    session.flush()
    job = Job(
        company=firm, source_id=source.id, external_id=str(n), title=title, url=f"https://x.com/{n}",
        location="Boston, MA", dedupe_key=f"k{n}", first_seen_at=utcnow(), last_seen_at=utcnow(),
        structured_fields={"fields": facts},
    )  # fmt: skip
    session.add(job)
    session.flush()
    session.add(
        Assessment(
            job_id=job.id, filter_passed=True, fit_score=score, explanation="Fits.",
            criteria_scores=[{"name": "field", "score": score / 10, "reason": "Right field"}],
            rubric_version=1,
        )
    )  # fmt: skip
    session.commit()
    return job


def label(name: str, title: str, value: str) -> LabeledPosting:
    return LabeledPosting.model_validate(
        {"id": name, "company": f"Co {name}", "title": title, "location": "Boston, MA",
         "text": "We hire people.", "label": value, "reason": "r"}
    )  # fmt: skip


def test_check_the_effect_of_one_change_is_not_mixed_with_a_later_one(session: Session) -> None:
    """The first change helped, the second did harm. The first one's page must not show the harm."""
    helped = propose_rubric_change(
        session, RubricChange(action="add", name="title fit", weight=3, description="Title fits.")
    ).id
    accept(session, helped)
    harmful = propose_rubric_change(
        session, RubricChange(action="add", name="hype", weight=3, description="Much hype.")
    ).id
    accept(session, harmful)
    labels_path().parent.mkdir(parents=True)
    rows = [("great", "Robot Engineer"), ("okay", "Data Analyst"), ("no", "Sales Lead")]
    labels_path().write_text(
        json.dumps({"cases": [label(v, title, v).model_dump() for v, title in rows]})
    )
    good = {"Robot Engineer": 9, "Data Analyst": 6, "Sales Lead": 1}

    def rate(prompt: str, names: list[str]) -> int:
        right = next(v for title, v in good.items() if f"Title: {title}" in prompt)
        return 10 - right if "hype" in names else right if "title fit" in names else 5

    app = create_app(
        "t", 8765, lambda: True, session_factory(session.get_bind()),
        open_eval=lambda: (Router([Scripted(rate)]), ["m"], ["m"]),
    )  # fmt: skip
    client = TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)
    client.get("/?t=t")
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/conversation").text)
    assert token
    page = client.post(
        f"/proposals/{helped}/effect", headers=ORIGIN, content=f"csrf={token.group(1)}"
    ).text
    row = re.search(r"Label pairs in the right order</td><td>([^<]+)</td><td>([^<]+)</td>", page)
    assert row
    says_so = re.search(r"later (rubric )?change|changes? (made|accepted) (since|after)", page)
    assert row.group(2) == "100%" or says_so, f"shows {row.group(1)} before, {row.group(2)} after"


def test_asking_to_follow_a_board_you_switched_off_does_not_say_you_have_it(
    session: Session,
) -> None:
    """Nothing is fetched from it, so "already in your sources" leaves the user waiting."""
    source = Source(
        kind="greenhouse", name="Acme", url="https://boards.greenhouse.io/acme", status="approved"
    )
    session.add(source)
    session.commit()
    disable_source(session, source.id)
    reply = {
        "answer": "I can suggest following Acme.",
        "source": {"kind": "greenhouse", "company": "Acme", "token": "acme"},
    }
    model = FakeProvider("m", replies=[json.dumps(reply)])
    answer = ask(session, Router([model]), ["m"], "Follow Acme again", "", "Robin Sample", [])
    assert answer.proposal_id is not None or re.search(
        r"switched (it )?off|approve|stopped", answer.text
    ), answer.text


def test_the_answer_knows_why_a_lower_score_ranks_first(session: Session) -> None:
    """The page's own question, "why is it ranked where it is", when points were taken off."""
    preferences_path().write_text("internship_rank_penalty: 3\n", encoding="utf-8")
    scored(session, 1, "Robotics Summer", 90, level="internship")
    scored(session, 2, "Robot Engineer", 75, level="new_grad")
    context = build_context(session, load_rubric(), "Robin Sample", [], None)
    assert "Job #1: Robot Engineer" in context and "Fit score: 75" in context
    assert "Job #2: Robotics Summer" in context and "Fit score: 90" in context
    assert re.search(r"lower|higher|points|penalty|moved", context), context


def test_the_answer_knows_that_scores_are_from_before_the_rubric_change(session: Session) -> None:
    """Between Accept and the next night the context held new weights beside old scores."""
    scored(session, 1, "Robot Engineer", 90)
    change = RubricChange(action="add", name="pay", weight=9, description="Pays well.")
    accept(session, propose_rubric_change(session, change).id)
    context = build_context(session, load_rubric(), "Robin Sample", [], None)
    assert "pay (weight 9)" in context and "Fit score: 90" in context
    assert re.search(
        r"older|old rubric|earlier|before|not (yet )?(been )?scored|version", context
    ), context


def test_the_ranking_eval_orders_internships_as_today_does(session: Session) -> None:
    """With a penalty, Today puts these internships last. The eval said FAIL: they are on top."""
    preferences_path().write_text("internship_rank_penalty: 10\n", encoding="utf-8")
    titles = {
        "Robot Engineer": ("great", 7, "new_grad"), "Data Analyst": ("okay", 6, "new_grad"),
        "Robot Summer": ("no", 9, "internship"), "Data Summer": ("no", 9, "internship"),
    }  # fmt: skip
    for n, (title, (_, score, level)) in enumerate(titles.items(), start=1):
        scored(session, n, title, score * 10, level=level)
    today = [job.title for job, _ in ranked_jobs(session, **current_rank_adjustments())]
    assert today[:2] == ["Robot Engineer", "Data Analyst"]
    model = Scripted(
        lambda prompt, names: next(v[1] for t, v in titles.items() if f"Title: {t}" in prompt),
        {title: level for title, (_, _, level) in titles.items()},
    )
    rubric = load_rubric()
    assert rubric
    cases = [label(f"c{n}", t, v[0]) for n, (t, v) in enumerate(titles.items())]
    report = run_ranking_eval(
        session, Router([model]), cases,
        DOC, rubric, HardConstraints(), ["m"], ["m"], load_preferences(),
    )  # fmt: skip
    assert report.passed and report.pair_accuracy == 1.0, report.summary()


def test_a_labeled_job_with_an_office_from_a_second_source_is_not_filtered_out(
    session: Session,
) -> None:
    """The job is on Today through its second listing, but the eval counted it as filtered out."""
    muse = Source(kind="themuse", name="The Muse", url="m", status="approved")
    board = Source(kind="greenhouse", name="Acme", url="b", status="approved")
    session.add_all([muse, board])
    session.commit()
    text = "We build robots in our offices."
    for source, place in ((muse, "Austin, TX"), (board, "Austin, TX; Boston, MA")):
        job = NormalizedJob(
            "Acme", "1", "Robot Engineer", f"https://x.com/{source.kind}", place, text
        )
        store_jobs(session, source, [job], partial=source is muse)
    job = session.query(Job).filter_by(source_id=muse.id).one()
    rules = HardConstraints(locations=["Boston, MA"])
    assert prefilter(session, job, rules) is None
    assert assess_filters(session, job, rules).filter_passed  # so it is shown, and can be labeled
    save_label(job, "great", "")
    rubric = load_rubric()
    assert rubric
    report = run_ranking_eval(
        session, Router([Scripted(lambda prompt, names: 9)]), load_labeled(labels_path()),
        DOC, rubric, rules, ["m"], ["m"],
    )  # fmt: skip
    assert report.great_filtered_out == [], report.summary()
