"""Merges, reposts, profile edits and labels keep what the user did (CH-329). Made-up data."""

from __future__ import annotations

import random
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.companies import decide_merge, merge_companies, pending_merges, split_company
from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Company, ExplorationPick, Job, Source, utcnow
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.labeling import labels_path, save_label
from careerhub.modules.jobs.rank_evals import load_labeled
from careerhub.modules.jobs.scoring import profile_snapshot, ranked_jobs
from careerhub.modules.jobs.store import NormalizedJob, only_visible_copies, store_jobs
from careerhub.modules.proposals import PreferenceChange, ProposalError, accept, propose
from careerhub.profile.changes import meaningful_changes
from careerhub.profile.files import preferences_path
from careerhub.profile.models import Education, ProfileDoc
from careerhub.web.today import gather_today

START = utcnow() - timedelta(days=30)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data" / "profile").mkdir(parents=True)
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def board(s: Session, name: str, kind: str = "greenhouse") -> Source:
    row = Source(kind=kind, name=name, url=f"https://{name}.example", status="approved")
    s.add(row)
    s.commit()
    return row


def listed(s: Session, source: Source, company: str, *ids: str, day: int = 0) -> None:
    jobs = [NormalizedJob(company, i, "Engineer", f"https://x.example/{i}", "Boston") for i in ids]
    store_jobs(s, source, jobs, now=START + timedelta(days=day), partial=source.kind == "themuse")
    for job in s.scalars(select(Job).where(Job.id.not_in(select(Assessment.job_id)))).all():
        s.add(Assessment(job_id=job.id, filter_passed=True, filter_results={}, fit_score=80))
    s.commit()


def shown(s: Session) -> list[str]:
    return sorted(job.external_id for job, _ in ranked_jobs(s))


def merge(s: Session) -> None:
    decide_merge(s, pending_merges(s)[0].id, accept=True)


def test_a_merge_keeps_two_openings(session: Session) -> None:
    acme, robotics = board(session, "acme"), board(session, "robotics")
    listed(session, robotics, "Acme Robotics", "r1")
    listed(session, acme, "Acme", "a1", "a2", day=1)
    merge(session)
    assert len(shown(session)) == 2


def test_after_a_merge_copies_lead_to_the_original(session: Session) -> None:
    acme, robotics, muse = (
        board(session, "acme"),
        board(session, "robotics"),
        board(session, "muse", "themuse"),
    )
    listed(session, acme, "Acme", "a1")
    listed(session, robotics, "Acme Robotics", "r1", day=1)
    listed(session, muse, "Acme Robotics", "m1", day=2)
    merge(session)
    listed(session, robotics, "Acme Robotics", day=5)  # that board drops it
    assert shown(session) == ["a1"]


def test_a_search_site_copy_joins_the_open_repost(session: Session) -> None:
    acme, muse = board(session, "acme"), board(session, "muse", "themuse")
    listed(session, acme, "Acme", "a1")
    listed(session, acme, "Acme", "a2", day=5)  # a1 closed, reposted
    listed(session, muse, "Acme", "m1", day=7)
    assert shown(session) == ["a2"]


def test_another_degree_or_field_scores_again() -> None:
    def snap(degree: str, interest: str = "AI") -> dict[str, list[str]]:
        school = Education(school="Example University", degree=degree)
        doc = ProfileDoc(name="Jane Sample", education=[school], skills=["Python"])
        return profile_snapshot(doc, None, None)

    assert meaningful_changes(snap("BS Physics"), snap("MS Physics"), 2, 5)


def test_accept_never_splits_a_place_into_letters(session: Session) -> None:
    text = "hard_constraints:\n  locations: Boston\n"
    preferences_path().write_text(text)
    with pytest.raises(ProposalError):
        accept(
            session,
            propose(session, PreferenceChange(key="locations", action="add", value="Austin")).id,
        )
    assert preferences_path().read_text() == text


def test_accept_explains_a_file_that_is_not_utf8(session: Session) -> None:
    preferences_path().write_text("hard_constraints:\n  locations: [Boston]\n")
    change = PreferenceChange(key="locations", action="add", value="Austin")
    proposal = propose(session, change)
    preferences_path().write_bytes("# caf\u00e9\n".encode("latin-1"))
    with pytest.raises(ProposalError):
        accept(session, proposal.id)


def test_a_pick_from_a_stopped_source_leaves_today(session: Session) -> None:
    beta = board(session, "beta")
    listed(session, beta, "Beta", "b1")
    job = session.scalars(select(Job)).one()
    session.add(ExplorationPick(job_id=job.id, picked_on=utcnow().date(), reason="r"))
    beta.status = "disabled"
    session.commit()
    assert gather_today(session).explore == []


def test_a_reason_like_a_ratio_leaves_the_labels_readable(session: Session) -> None:
    listed(session, board(session, "acme"), "Acme", "a1", "a2")
    for job in session.scalars(select(Job)).all():
        save_label(job, "great", "9:5")
    assert len(load_labeled(labels_path())) == 2


def test_openings_on_two_boards_pair_up_after_a_merge(session: Session) -> None:
    acme, robotics = board(session, "acme"), board(session, "robotics")
    listed(session, robotics, "Acme Robotics", "r1", "r2")
    listed(session, acme, "Acme", "a1", "a2", day=1)
    merge(session)
    assert shown(session) == ["r1", "r2"]


@pytest.mark.parametrize(
    ("old", "new", "again"),
    [
        ("Portland, OR", "Portland, ME", True),
        ("Machine Learnng", "Machine Learning", False),
        ("Boston Univrsity", "Boston University", False),
        ("Data Science", "Data-Science", False),
        ("Machine Leanring", "Machine Learning", False),
        ("Desgin of Machines", "Design of Machines", False),
        ("S\u00e3o Paulo, Brazil", "Sao Paulo, Brazil", False),
    ],
)
def test_a_short_word_is_no_typo_and_a_typo_still_is(old: str, new: str, again: bool) -> None:
    def snap(interest: str) -> dict[str, list[str]]:
        return profile_snapshot(ProfileDoc(name="Jane Sample", interests=[interest]), None, None)

    assert bool(meaningful_changes(snap(old), snap(new), 2, 5)) is again


def put(
    session: Session, source: Source, company: str, key: str, title: str, day: int,
    place: str | None = "Boston",
) -> None:  # fmt: skip
    """List one posting at `source`, which names its company as the real boards do."""
    job = NormalizedJob(
        company, key, title, f"https://x.example/{key}", place,
        raw_payload={"company_name": company},
    )  # fmt: skip
    store_jobs(
        session, source, [job], now=START + timedelta(days=day),
        partial=source.kind == "themuse", close_missing=source.kind != "manual",
    )  # fmt: skip


def undo(session: Session) -> None:
    acme = session.scalars(select(Company).where(Company.name == "Acme")).one()
    split_company(session, acme, "Acme Robotics")


def state(session: Session) -> tuple[list[str], dict[str, int | None]]:
    cards = session.scalars(only_visible_copies(select(Job).where(Job.status != "closed")))
    links = {job.external_id: job.duplicate_of_id for job in session.scalars(select(Job))}
    return sorted(job.external_id for job in cards), links


def test_undoing_a_merge_puts_back_a_copy_whose_title_was_edited(session: Session) -> None:
    acme, robotics = board(session, "acme"), board(session, "robotics")
    muse = board(session, "muse", "themuse")
    put(session, acme, "Acme", "a1", "Engineer II", 0)
    put(session, robotics, "Acme Robotics", "r1", "Engineer", 1)
    put(session, muse, "Acme Robotics", "m1", "Engineer", 2)
    put(session, robotics, "Acme Robotics", "r1", "Engineer II", 3)
    before = state(session)
    merge(session)
    assert state(session)[0] == ["a1"]
    undo(session)
    assert state(session) == before and before[0] == ["a1", "r1"]


def test_undoing_a_merge_puts_back_a_copy_of_a_job_you_added(session: Session) -> None:
    acme, robotics = board(session, "acme"), board(session, "robotics")
    put(session, acme, "Acme", "a1", "Engineer", 0, None)
    put(session, board(session, "hand", "manual"), "Acme Robotics", "h1", "Engineer", 1, None)
    put(session, robotics, "Acme Robotics", "r1", "Engineer", 2)
    before = state(session)
    merge(session)
    undo(session)
    assert state(session) == before


def test_undoing_a_merge_puts_a_search_sites_copy_back_with_the_open_repost(
    session: Session,
) -> None:
    acme, robotics = board(session, "acme"), board(session, "robotics")
    put(session, acme, "Acme", "a1", "Engineer", 0)
    put(session, robotics, "Acme Robotics", "r1", "Engineer", 1)
    put(session, robotics, "Acme Robotics", "r2", "Engineer", 2)
    put(session, board(session, "muse", "themuse"), "Acme Robotics", "m1", "Engineer", 3)
    before = state(session)
    merge(session)
    assert state(session)[0] == ["a1"]
    undo(session)
    assert state(session) == before and before[0] == ["a1", "r2"]


def test_a_merge_joins_a_repost_whose_first_posting_has_ended(session: Session) -> None:
    acme, robotics = board(session, "acme"), board(session, "robotics")
    put(session, acme, "Acme", "a1", "Engineer", 0)
    put(session, robotics, "Acme Robotics", "r1", "Engineer", 1)
    put(session, acme, "Acme", "a2", "Engineer", 3)
    merge(session)
    assert len(state(session)[0]) == 1


@pytest.mark.parametrize("seed", range(12))
def test_undoing_any_merge_restores_every_link(session: Session, seed: int) -> None:
    """Random weeks of listings at two boards and a search site; the same ones on each run."""
    chance = random.Random(seed)
    sources = {
        "a": (board(session, "acme"), "Acme"),
        "r": (board(session, "robotics"), "Acme Robotics"),
        "m": (board(session, "muse", "themuse"), "Acme Robotics"),
    }
    listing: dict[str, dict[str, str]] = {name: {} for name in sources}
    for day in range(8):
        for name, (source, company) in sources.items():
            jobs = {k: t for k, t in listing[name].items() if chance.random() > 0.25}
            if day == 0 or chance.random() < 0.6:
                jobs[f"{name}{day}"] = chance.choice(["Engineer", "Engineer", "Engineer II"])
            listing[name] = jobs
            found = [
                NormalizedJob(
                    company, key, title, f"https://x.example/{key}", "Boston",
                    raw_payload={"company_name": company},
                )
                for key, title in jobs.items()
            ]  # fmt: skip
            now = START + timedelta(days=day)
            store_jobs(session, source, found, now=now, partial=source.kind == "themuse")
    before = state(session)
    merge(session)
    links = state(session)[1]
    by_id = {job.id: job.external_id for job in session.scalars(select(Job))}
    assert all(links[by_id[link]] is None for link in links.values() if link)
    undo(session)
    assert state(session) == before


@pytest.mark.parametrize("first", ["Acme Robotics", "Acme Labs"])
def test_two_merges_are_undone_in_either_order(session: Session, first: str) -> None:
    put(session, board(session, "labs"), "Acme Labs", "l1", "Engineer", 0, None)
    put(session, board(session, "hand", "manual"), "Acme Robotics", "h1", "Engineer", 1, None)
    put(session, board(session, "robotics"), "Acme Robotics", "r1", "Engineer", 2)
    put(session, board(session, "acme"), "Acme", "a1", "Designer", 3)

    def company(name: str) -> Company:
        return session.scalars(select(Company).where(Company.name == name)).one()

    before = state(session)
    for name in ("Acme Robotics", "Acme Labs"):
        merge_companies(session, company("Acme"), company(name))
    for name in sorted(("Acme Robotics", "Acme Labs"), key=lambda n: n != first):
        split_company(session, company("Acme"), name)
    assert state(session) == before and before[0] == ["a1", "h1", "l1"]
