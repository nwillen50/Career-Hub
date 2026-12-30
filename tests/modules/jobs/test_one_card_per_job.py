"""Scoring sees the end of a posting, and one job is one card (CH-345). Made-up data."""

from __future__ import annotations

import hashlib
import json
import random
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from careerhub.core.models import Assessment, Base, Company, Job, Source, utcnow
from careerhub.llm import Destination, Router
from careerhub.llm.fake import FakeProvider
from careerhub.llm.validated import ValidationFailed
from careerhub.modules.jobs import NormalizedJob, store_jobs
from careerhub.modules.jobs.interests import Suggestion, suggestions
from careerhub.modules.jobs.rank_evals import LabeledPosting, RankingReport, _measure
from careerhub.modules.jobs.reactions import react
from careerhub.modules.jobs.scoring import (
    MAX_POSTING_CHARS,
    build_request,
    input_hash,
    posting_facts,
    preferences_text,
    profile_text,
    score_job,
)
from careerhub.modules.jobs.store import only_visible_copies
from careerhub.profile.models import ProfileDoc
from careerhub.profile.rubric import starter_rubric

START = datetime(2026, 9, 1, 6, tzinfo=UTC)
DAY = timedelta(days=1)
ROLE = "Software Engineer"


@pytest.fixture
def session(tmp_path: object, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = Session(engine)
    for kind in ("greenhouse", "themuse"):
        db.add(Source(kind=kind, name=kind, url=kind, status="approved"))
    db.commit()
    return db


def posting(number: str, title: str = ROLE) -> NormalizedJob:
    return NormalizedJob("Acme", number, title, f"https://x/{number}", "Boston, MA", "Text")


def fetch(session: Session, kind: str, jobs: list[NormalizedJob], now: datetime) -> None:
    source = session.scalars(select(Source).where(Source.kind == kind)).one()
    store_jobs(session, source, jobs, now=now, partial=kind == "themuse")
    source.last_fetched_at = now
    session.commit()


def cards(session: Session) -> list[Job]:
    return list(session.scalars(only_visible_copies(select(Job).where(Job.status != "closed"))))


def shown(session: Session) -> list[str]:
    return [job.external_id for job in cards(session)]


@pytest.mark.parametrize("length", [100, MAX_POSTING_CHARS + 1_500])
def test_the_scorer_sees_the_last_line_of_a_posting(length: int) -> None:
    text = "Build things. " * (length // 14) + "\nEmployment type: Contract"
    job = Job(title=ROLE, raw_text=text, company=Company(name="Acme"), structured_fields={})
    prompt = build_request(job, ProfileDoc(name="Jane Sample"), starter_rubric()).prompt
    assert "Employment type: Contract" in prompt


def test_a_long_posting_scored_without_its_last_line_is_scored_again() -> None:
    job = Job(title=ROLE, raw_text="Build things. " * 600 + "Employment type: Contract")
    job.structured_fields = {}
    doc = ProfileDoc(name="Jane Sample")
    before = [profile_text(doc, None), preferences_text(doc, None)]  # how it was hashed until now
    material = json.dumps([*before, ROLE, job.raw_text, posting_facts(job)], sort_keys=True)
    old = hashlib.sha256(material.encode()).hexdigest()
    assert input_hash(job, doc) != old
    job.raw_text = "Short."
    material = json.dumps([*before, ROLE, job.raw_text, posting_facts(job)], sort_keys=True)
    assert input_hash(job, doc) == hashlib.sha256(material.encode()).hexdigest()  # not paid twice


def test_a_repost_that_the_search_site_shows_first_is_one_card(session: Session) -> None:
    for day, search, board in ((0, ["m1"], ["1"]), (1, [], []), (30, ["m2"], ["2"])):
        now = START + day * DAY
        fetch(session, "themuse", [posting(n) for n in search], now)
        fetch(session, "greenhouse", [posting(n) for n in board], now)
    assert shown(session) == ["m2"]


def test_a_search_site_does_not_bring_back_an_opening_that_ended(session: Session) -> None:
    for day, board in ((0, ["1", "2"]), (1, ["2"]), (2, ["2"])):
        now = START + day * DAY
        fetch(session, "greenhouse", [posting(n) for n in board], now)
        fetch(session, "themuse", [posting("m1")], now)
    assert shown(session) == ["2"]
    fetch(session, "greenhouse", [], START + 3 * DAY)  # now nothing but the search site has it
    assert shown(session) == ["m1"]


@pytest.mark.parametrize("seed", range(12))
def test_an_open_job_always_has_a_card(session: Session, seed: int) -> None:
    """Openings come and go at random, up to two of one role; the search site lags behind."""
    chance = random.Random(seed)
    number = 0
    listed: dict[str, str] = {}
    found: dict[str, str] = {}
    for day in range(25):
        listed = {n: role for n, role in listed.items() if chance.random() > 0.1}
        for role in ("Engineer", "Analyst"):
            if chance.random() < 0.3 and list(listed.values()).count(role) < 2:
                number += 1
                listed[str(number)] = role
            if role in listed.values() and role not in found and chance.random() < 0.4:
                number += 1
                found[role] = f"m{number}"
            elif role not in listed.values() and chance.random() < 0.5:
                found.pop(role, None)
        board = [posting(n, role) for n, role in listed.items()]
        search = [posting(n, role) for role, n in found.items() if chance.random() < 0.8]
        fetches = [("greenhouse", board), ("themuse", search)]
        chance.shuffle(fetches)
        for kind, jobs in fetches:
            fetch(session, kind, jobs, START + day * DAY)
        on_cards = Counter(job.title for job in cards(session))
        for role, openings in Counter(listed.values()).items():
            assert on_cards[role] >= openings, (seed, day, role)


def test_a_reposted_job_is_one_liked_job(session: Session) -> None:
    for day, number, title in ((0, "1", ROLE), (20, "2", ROLE), (40, "3", "Data Analyst")):
        fetch(session, "greenhouse", [posting(number, title)], START + day * DAY)
        job = session.scalars(select(Job).where(Job.external_id == number)).one()
        job.structured_fields = {"fields": {"role_focus": "climate modeling"}}
        react(session, job.id, "interested")
        expected = [Suggestion("climate modeling", 2)] if number == "3" else []
        assert suggestions(session, []) == expected


def measured(rows: list[tuple[str, float | None]], unscored: bool = False) -> RankingReport:
    cases = [
        LabeledPosting(id=f"{n}", company="c", title="t", text="x", label=label, reason="r")  # type: ignore[arg-type]
        for n, (label, _) in enumerate(rows)
    ]
    report = RankingReport(total=len(cases), unscored=[c.id for c in cases] if unscored else [])
    _measure(report, cases, {f"{n}": score for n, (_, score) in enumerate(rows)})
    return report


def test_equal_scores_never_pass_by_the_order_of_the_file() -> None:
    rows: list[tuple[str, float | None]] = [("great", 70.0)] * 3 + [("no", 70.0)] * 3
    assert not measured(rows).passed and not measured(rows[::-1]).passed


def test_an_eval_that_scored_nothing_does_not_say_pass() -> None:
    summary = measured([("great", None), ("no", None)], unscored=True).summary()
    assert "PASS" not in summary and "INCOMPLETE" in summary


def test_another_model_behind_the_same_name_is_asked_at_once(session: Session) -> None:
    fetch(session, "greenhouse", [posting("1")], utcnow())
    job = session.scalars(select(Job)).one()
    session.add(Assessment(job_id=job.id, filter_passed=True))
    session.commit()

    def asked(model: str) -> bool:
        provider = FakeProvider("claude", Destination.CLOUD, replies=["nope"])
        provider.model = model
        try:
            score_job(session, Router([provider]), job, DOC, starter_rubric(), ["claude"])
        except ValidationFailed:
            pass
        except Exception as error:
            assert type(error).__name__ == "Postponed"
        return bool(provider.requests)

    for _ in range(3):
        assert asked("small")
        tries = dict(job.structured_fields["tries"])
        last = datetime.fromisoformat(tries["scoring"]["last"]) - DAY
        tries["scoring"] = {**tries["scoring"], "last": last.isoformat()}
        job.structured_fields = {**job.structured_fields, "tries": tries}
        session.commit()
    assert not asked("small")
    assert asked("large")


DOC = ProfileDoc(name="Jane Sample")
