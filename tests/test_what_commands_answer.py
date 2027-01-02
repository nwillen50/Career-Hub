"""What commands and suggestions answer (the gaps of a mutation pass). Made-up data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

from careerhub import cli
from careerhub.core.migrate import migrate
from careerhub.core.models import PlanBlock, RunLog, utcnow
from careerhub.core.secrets import InMemoryKeyStore, new_database_key
from careerhub.core.storage import open_database, open_engine, session_factory
from careerhub.modules.jobs.manual import ManualJobError, add_job
from careerhub.modules.network.mappings import SavedMapping, load_mapping, save_mapping
from careerhub.modules.proposals import (
    PreferenceChange,
    declined_proposals,
    propose,
    reject,
    scores_again,
)
from careerhub.pipeline import NightlyReport


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


@pytest.mark.parametrize(("problem", "code"), [("run failed: x", 1), ("backup failed: x", 0)])
def test_a_failed_night_ends_with_an_error(
    session: Session, monkeypatch: pytest.MonkeyPatch, problem: str, code: int
) -> None:
    monkeypatch.setattr(cli, "run_nightly", lambda *_: NightlyReport(problems=[problem]))
    assert cli.main(["nightly"], InMemoryKeyStore()) == code


def test_the_morning_says_that_last_night_never_began(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, seen = InMemoryKeyStore(), []
    engine = open_database(store)
    migrate(engine)
    with session_factory(engine)() as real:
        then = utcnow() - timedelta(hours=30)
        real.add(RunLog(step="nightly", status="succeeded", started_at=then, finished_at=then))
        real.commit()

    def note(state: Any, *_: Any) -> None:
        seen.append(state.never_started)

    monkeypatch.setattr(cli, "notify_once_a_day", note)
    assert cli._notify(store, wait=True, sleep=lambda _: None) == 0
    assert seen == [True]


def test_an_import_says_who_moved_and_a_new_choice_of_column_wins(
    session: Session, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "list.csv"
    path.write_text("Name,Employer,Office,Email\nAda Sample,Acme,Beta,ada@example.com\n")
    save_mapping("list.csv", SavedMapping({"company": "Employer"}, None, "Northfield"))
    assert cli._people_import(session, path) == 0
    assert "moved" not in capsys.readouterr().out
    assert cli._people_import(session, path, ["--map", "company=Office"]) == 0
    assert "1 of them moved to the employer the list gives now." in capsys.readouterr().out
    saved = load_mapping("list.csv")
    assert saved is not None and saved.mapping == {"company": "Office"}


def test_hub_plan_counts_what_you_did_this_week(
    session: Session, capsys: pytest.CaptureFixture[str]
) -> None:
    start = utcnow() - timedelta(hours=3)
    session.add(
        PlanBlock(
            kept_at=start - timedelta(hours=1),
            plan_until=start + timedelta(days=7),
            starts_at=start,
            done_at=utcnow(),
            ends_at=start + timedelta(hours=1),
            kind="apply",
            title="Apply",
        )
    )
    session.commit()
    assert cli._plan(session) == 0
    assert "of 4h left; 60 minutes done this week" in capsys.readouterr().out


def test_a_suggestion_says_when_jobs_are_scored_again_and_is_listed_while_it_can_reopen(
    session: Session,
) -> None:
    now = datetime(2027, 1, 6, 12, 0, tzinfo=UTC)
    mode = propose(session, PreferenceChange(key="remote_ok", action="set", value=False), now)
    word = propose(
        session, PreferenceChange(key="excluded_title_words", action="add", value="Sales"), now
    )
    assert (scores_again(mode), scores_again(word)) == (True, False)
    reject(session, word.id, now)
    days = cli.load_settings().declined_keep_days
    assert declined_proposals(session, now + timedelta(days=days)) == [word]
    assert declined_proposals(session, now + timedelta(days=days, minutes=1)) == []


def test_a_link_asks_the_right_site_and_an_unlisted_job_is_not_added(session: Session) -> None:
    asked: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        if "ashby" in request.url.host:
            job = {
                "id": "j1",
                "title": "Engineer",
                "jobUrl": "https://x.example",
                "isListed": False,
            }
            return httpx.Response(200, json={"jobs": [job]})
        return httpx.Response(200, json={"id": "p1", "text": "Engineer", "hostedUrl": "https://l"})

    client = httpx.Client(transport=httpx.MockTransport(reply))
    add_job(session, "https://jobs.eu.lever.co/acme/p1", client=client)
    assert asked == ["api.eu.lever.co"]
    with pytest.raises(ManualJobError, match="may be closed"):
        add_job(session, "https://jobs.ashbyhq.com/acme/j1", client=client)
