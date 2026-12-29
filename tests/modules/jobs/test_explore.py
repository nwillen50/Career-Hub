"""The daily exploration pick (CH-242, ADR-0051). Saved data only; no model."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Company, ExplorationPick, Job, Source, utcnow
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.applications import track
from careerhub.modules.jobs.explore import choose, current_picks, pick_for, topic_words
from careerhub.modules.jobs.reactions import react
from careerhub.web.today import gather_today

DAY = date(2026, 12, 23)
NOON = datetime(2026, 12, 23, 17, tzinfo=UTC)  # noon in New York


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def add(session: Session, title: str, score: float, focus: str | None, company: str = "") -> Job:
    source = session.query(Source).first() or Source(kind="lever", name="s", url="u")
    name = company or f"{title} Co"
    firm = session.query(Company).filter_by(name=name).first() or Company(
        name=name, name_key=name.lower()
    )
    session.add_all([source, firm])
    session.flush()
    now = utcnow()
    job = Job(
        company_id=firm.id, source_id=source.id, external_id=title, title=title, url="https://e.x",
        dedupe_key=title, first_seen_at=now, last_seen_at=now,
        structured_fields={"fields": {"role_focus": focus}},
    )  # fmt: skip
    session.add(job)
    session.flush()
    session.add(Assessment(job_id=job.id, filter_passed=True, fit_score=score, explanation="Fits."))
    session.commit()
    return job


@pytest.fixture
def usual(session: Session) -> Session:
    """Five top jobs in robotics, at one company."""
    for n in range(5):
        add(session, f"Top {n}", 95 - n, "robotics", "Acme")
    return session


def chosen(session: Session, count: int = 1, interests: tuple[str, ...] = ()) -> list[str]:
    return [job.title for job, _ in choose(session, interests, count, 55)]


def test_a_different_field_wins_over_a_better_scored_usual_one(usual: Session) -> None:
    add(usual, "More of the same", 89, "robotics, perception", "Acme")
    add(usual, "Known company", 88, None, "Acme")
    add(usual, "New company", 87, "robotics")
    add(usual, "Health", 70, "health analytics")
    assert chosen(usual, 2) == ["Health", "New company"]
    job, reason = choose(usual, (), 1, 55)[0]
    assert reason == "A different field from your top jobs: health analytics."


def test_stated_interests_liked_fields_and_weak_scores_are_not_picked(usual: Session) -> None:
    add(usual, "Health", 80, "Health analytics", "Acme")
    add(usual, "Weak", 40, "gardening")
    assert chosen(usual, interests=("health",)) == []
    liked = add(usual, "Liked", 60, "health policy", "Acme")
    react(usual, liked.id, "interested")
    assert chosen(usual) == []


def test_a_field_turned_down_is_never_picked_but_other_reasons_do_not_count(usual: Session) -> None:
    refused = add(usual, "Ads", 80, "ad tech")
    react(usual, refused.id, "not_interested", "field")
    far = add(usual, "Maps", 79, "geospatial")
    react(usual, far.id, "not_interested", "location")
    add(usual, "More ads", 78, "ad auctions")
    add(usual, "More maps", 70, "geospatial data")
    assert chosen(usual, 2) == ["More maps"]


def test_one_day_gets_its_picks_once_and_a_job_is_never_picked_twice(usual: Session) -> None:
    health = add(usual, "Health", 80, "health")
    add(usual, "Music", 70, "music")
    assert pick_for(usual, DAY, [], 1, 55) == 1
    assert pick_for(usual, DAY, [], 1, 55) == 0  # a second run the same day
    assert [job.id for job, _ in current_picks(usual, DAY, 1)] == [health.id]
    assert pick_for(usual, date(2026, 12, 24), [], 2, 55) == 1
    assert [job.title for job, _ in current_picks(usual, date(2026, 12, 24), 1)] == ["Music"]
    assert pick_for(usual, date(2026, 12, 25), [], 0, 55) == 0  # switched off
    assert usual.query(ExplorationPick).count() == 2


@pytest.mark.parametrize("how", ["reacted", "tracked", "closed", "now a top job", "filtered out"])
def test_a_pick_leaves_today_once_it_is_handled_or_gone(usual: Session, how: str) -> None:
    health = add(usual, "Health", 80, "health")
    pick_for(usual, DAY, [], 1, 55)
    today = gather_today(usual, NOON)
    assert [entry.title for entry, _ in today.explore] == ["Health"] and len(today.jobs) == 5
    if how == "reacted":
        react(usual, health.id, "interested")
    elif how == "tracked":
        track(usual, health.id, "applied")
    elif how == "closed":
        health.status = "closed"
    elif how == "filtered out":
        usual.query(Assessment).filter_by(job_id=health.id).one().filter_passed = False
    else:
        usual.query(Assessment).filter_by(job_id=health.id).one().fit_score = 99
    usual.commit()
    assert gather_today(usual, NOON).explore == []


def test_topic_words_ignore_filler_and_odd_values() -> None:
    assert topic_words("Applied ML, Computer Vision systems") == {
        "vision",
        "machine",
        "learning",
    }
    assert topic_words(None) == topic_words(["x"]) == topic_words("engineering") == set()


def test_an_old_pick_is_not_shown_and_the_setting_hides_picks_at_once(
    usual: Session, tmp_path: Path
) -> None:
    """The same pick stayed on Today for as long as no new one replaced it."""
    add(usual, "Health", 80, "health")
    pick_for(usual, DAY, [], 1, 55)
    assert len(current_picks(usual, date(2026, 12, 24), 1)) == 1
    assert current_picks(usual, date(2026, 12, 25), 1) == []
    (tmp_path / "settings.json").write_text('{"exploration_picks": 0}', encoding="utf-8")
    assert gather_today(usual, NOON).explore == []


def test_the_same_job_under_another_posting_is_not_picked_or_shown(usual: Session) -> None:
    first = add(usual, "Health", 80, "health")
    again = add(usual, "Health again", 79, "health", "Health Co")
    again.dedupe_key = first.dedupe_key
    usual.commit()
    assert pick_for(usual, DAY, [], 1, 55) == 1
    assert chosen(usual, 2) == []
    react(usual, again.id, "interested")
    assert current_picks(usual, DAY, 1) == []


def test_a_field_named_only_with_common_words_can_be_turned_down(usual: Session) -> None:
    refused = add(usual, "Pipelines", 80, "Data engineering")
    react(usual, refused.id, "not_interested", "field")
    add(usual, "More pipelines", 79, "data  engineering")
    add(usual, "Health data", 70, "health data")
    assert chosen(usual, 2) == ["Health data"]


def test_a_company_in_the_tracker_is_not_a_new_one(usual: Session) -> None:
    tracked = add(usual, "Tracked", 80, "robotics", "Bolt")
    track(usual, tracked.id, "applied")
    add(usual, "Second role", 79, "robotics", "Bolt")
    assert chosen(usual) == []


@pytest.mark.parametrize(
    ("interest", "focus"),
    [("machine learning", "applied ML"), ("NLP", "natural language processing")],
)
def test_a_shortened_interest_is_not_a_different_field(
    usual: Session, interest: str, focus: str
) -> None:
    assert topic_words(interest) & topic_words(focus)
    add(usual, "Known", 85, focus)
    add(usual, "New", 80, "marine biology")
    assert chosen(usual, interests=(interest,)) == ["New"]


def test_fields_that_only_share_a_vague_word_are_different(usual: Session) -> None:
    refused = add(usual, "BI", 80, "BI reporting")
    react(usual, refused.id, "not_interested", "field")
    add(usual, "Research", 79, "artificial intelligence")
    assert chosen(usual) == ["Research"]  # CH-303
    assert topic_words("AI") == topic_words("artificial intelligence")
