"""One bad posting or one typo never costs the whole nightly run (bug CH-229)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

import careerhub.pipeline as pipeline
from careerhub.core.backup import list_backups
from careerhub.core.migrate import migrate
from careerhub.core.models import Job, RunLog
from careerhub.core.secrets import InMemoryKeyStore, new_database_key
from careerhub.core.settings import Settings
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import approve_source, propose_source
from careerhub.modules.jobs.adapters import ADAPTERS
from careerhub.modules.jobs.ingest import FetchError
from careerhub.pipeline import NightlyReport, run_nightly
from careerhub.profile.files import ProfileFileError, load_preferences

GOOD = {
    "greenhouse": {"id": 1, "title": "Engineer", "absolute_url": "https://example.com/1"},
    "lever": {"id": "1", "text": "Engineer", "hostedUrl": "https://example.com/1"},
    "ashby": {"id": "1", "title": "Engineer", "jobUrl": "https://example.com/1"},
    "themuse": {
        "id": 1,
        "name": "Engineer",
        "company": {"name": "Acme"},
        "refs": {"landing_page": "https://example.com/1"},
    },
}
TITLE = {"greenhouse": "title", "lever": "text", "ashby": "title", "themuse": "name"}


def reply(kind: str, records: list[Any]) -> httpx.Response:
    if kind == "lever":
        return httpx.Response(200, content=json.dumps(records))
    key = "results" if kind == "themuse" else "jobs"
    return httpx.Response(200, content=json.dumps({key: records}))


def client(kind: str, records: list[Any]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(lambda _: reply(kind, records)))


class Env:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.engine = open_engine(folder / "t.db", new_database_key())
        migrate(self.engine)
        self.sessions = session_factory(self.engine)

    def approve(self, kind: str, name: str = "Acme") -> None:
        with self.sessions() as session:
            address = f"https://example.com/{name}"
            source = propose_source(session, kind, name, address, {"board": name.lower()})
            approve_source(session, source.id)

    def run(self, http: httpx.Client) -> NightlyReport:
        return run_nightly(self.engine, InMemoryKeyStore(), Settings(source_retries=0), http)

    def open_titles(self) -> list[str]:
        with self.sessions() as session:
            query = select(Job.title).where(Job.status != "closed").order_by(Job.title)
            return list(session.scalars(query))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    return Env(tmp_path)


def bad_records(kind: str) -> list[Any]:
    good, title = GOOD[kind], TITLE[kind]
    no_title = {key: value for key, value in good.items() if key != title}
    return [
        {**good, "id": 2, title: None},
        {**good, "id": 3, title: 12},
        {**good, "id": 4, title: "  "},
        {**good, "id": None},
        {**no_title, "id": 5},
        "not a record",
        None,
    ]


@pytest.mark.parametrize("kind", list(GOOD))
def test_bad_postings_are_skipped_and_the_good_ones_are_kept(env: Env, kind: str) -> None:
    env.approve(kind)
    bad = bad_records(kind)
    report = env.run(client(kind, [*bad, GOOD[kind]]))
    assert env.open_titles() == ["Engineer"]
    assert report.sources_failed == 0
    assert f"Acme: {len(bad)} posting(s) could not be read and were skipped" in report.notes
    assert report.shortlist_path and list_backups()


@pytest.mark.parametrize("kind", list(GOOD))
def test_a_listing_with_no_readable_posting_is_a_failed_fetch(env: Env, kind: str) -> None:
    env.approve(kind)
    with env.sessions() as session:
        source = pipeline.approved_sources(session)[0]
        with pytest.raises(FetchError):
            ADAPTERS[kind](session, source, client(kind, bad_records(kind)))


def test_a_stored_job_whose_posting_becomes_unreadable_is_not_closed(env: Env) -> None:
    env.approve("lever")
    second = {**GOOD["lever"], "id": "2", "text": "Analyst"}
    env.run(client("lever", [GOOD["lever"], second]))
    env.run(client("lever", [GOOD["lever"], {**second, "text": None}]))
    assert env.open_titles() == ["Analyst", "Engineer"]


def test_half_an_emoji_and_an_odd_location_are_stored_safely(env: Env) -> None:
    env.approve("greenhouse")
    odd = {
        **GOOD["greenhouse"],
        "title": "Engineer \ud83d",
        "content": "Build things \ud83d",
        "location": {"name": ["Boston"]},
    }
    report = env.run(client("greenhouse", [odd]))
    assert env.open_titles() == ["Engineer ?"]
    assert not any("failed" in problem for problem in report.problems)


def test_a_crash_in_one_source_does_not_stop_the_next(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.approve("lever", "Broken")
    env.approve("greenhouse")

    def crash(session: Any, *_: Any) -> Any:
        session.add(RunLog(step=None))  # leaves the session needing a rollback
        session.flush()

    monkeypatch.setitem(ADAPTERS, "lever", crash)
    report = env.run(client("greenhouse", [GOOD["greenhouse"]]))
    assert env.open_titles() == ["Engineer"]
    assert (report.sources_ok, report.sources_failed) == (1, 1)
    with env.sessions() as session:
        assert session.scalars(select(RunLog)).one().status == "succeeded"


def test_a_crash_on_one_job_does_not_stop_the_others(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env.approve("greenhouse")
    second = {**GOOD["greenhouse"], "id": 2, "title": "Analyst"}
    real, seen = pipeline.assess_filters, []

    def crash(session: Any, job: Job, *rest: Any) -> Any:
        seen.append(job.title)
        if job.title == "Engineer":
            raise RuntimeError("secret posting text")
        return real(session, job, *rest)

    monkeypatch.setattr(pipeline, "assess_filters", crash)
    monkeypatch.setattr(pipeline._LOG.parent, "propagate", True)
    report = env.run(client("greenhouse", [GOOD["greenhouse"], second]))
    assert sorted(seen) == ["Analyst", "Engineer"]
    assert "1 jobs could not be understood or scored" in report.problems
    assert "RuntimeError at test_one_bad_record.py" in caplog.text
    assert "secret posting text" not in caplog.text


@pytest.mark.parametrize(
    "name, text",
    [("profile/preferences.yaml", "locatoins: [Boston]\n"), ("settings.json", '{"nope": 1}')],
)
def test_a_typo_in_a_file_still_leaves_a_backup(env: Env, name: str, text: str) -> None:
    env.approve("greenhouse")
    path = env.folder / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    report = env.run(client("greenhouse", [GOOD["greenhouse"]]))
    assert any("shortlist page could not be written" in problem for problem in report.problems)
    assert list_backups()


def test_a_date_that_does_not_exist_is_a_clear_file_error(tmp_path: Path) -> None:
    path = tmp_path / "preferences.yaml"
    path.write_text("timeline: {latest_start: 2027-06-31}\n")
    with pytest.raises(ProfileFileError, match="a date that doesn't exist"):
        load_preferences(path)
