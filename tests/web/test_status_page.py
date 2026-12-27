"""The System status tab (CH-144). Read-only; saved data; no keys, prompts, or profile text."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import pytest
from a11y import check_page
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from careerhub.core.companies import get_or_create_company, suggest_merges
from careerhub.core.migrate import migrate
from careerhub.core.models import LLMUsage, Source, utcnow
from careerhub.core.runlock import only_run
from careerhub.core.runlog import (
    MAX_LINE,
    MAX_LINES,
    close_interrupted_runs,
    finish_run,
    save_messages,
    start_run,
)
from careerhub.core.secrets import InMemoryKeyStore, new_database_key
from careerhub.core.settings import Settings, save_settings
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm.providers import api_key_name
from careerhub.web.app import create_app
from careerhub.web.status_view import MAX_RUNS, gather_status

TOKEN = "t"
PORT = 8765
SECRET = "sk-super-secret-key-value"


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def web(session: Session, store: InMemoryKeyStore | None = None) -> TestClient:
    app = create_app(
        TOKEN,
        PORT,
        lambda: True,
        session_factory(session.get_bind()),
        store or InMemoryKeyStore(),
        lambda: False,
    )
    c = TestClient(app, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)
    c.get(f"/?t={TOKEN}")
    return c


def test_empty_system_shows_every_section_with_an_empty_state(session: Session) -> None:
    html = web(session).get("/status").text
    for phrase in (
        "No runs yet.",
        "No sources yet.",
        "$0.00 of $20.00 this month",
        "none yet (run hub models add)",
        "Scoring is off until the profile is ready.",
        "0 proposed job sources",
        "0 company merge suggestions",
    ):
        assert phrase in html, phrase
    assert check_page(html) == []


def test_runs_sources_spending_and_waiting_items(session: Session) -> None:
    ok = start_run(session, "nightly")
    finish_run(session, ok, 3)
    bad = start_run(session, "nightly")
    finish_run(session, bad, 0, ConnectionError())
    session.add_all(
        [
            Source(
                kind="greenhouse",
                name="Acme",
                url="u1",
                status="approved",
                health="ok",
                last_fetched_at=utcnow() - timedelta(hours=2),
            ),
            Source(kind="lever", name="Globex", url="u2", status="proposed"),
            Source(
                kind="manual", name="Added by you", url="manual://added-by-you", status="approved"
            ),
            LLMUsage(provider="p", model="m", cost_usd=1.25),
        ]
    )
    get_or_create_company(session, "Acme")
    get_or_create_company(session, "Acme Robotics")
    session.commit()
    suggest_merges(session)
    html = web(session).get("/status").text
    assert "ConnectionError" in html and "succeeded" in html and "failed" in html
    assert "Acme" in html and "Globex" in html and "Added by you" not in html
    assert "$1.25 of $20.00 this month" in html
    assert "1 proposed job source:" in html and "1 company merge suggestion:" in html


def test_only_the_latest_runs_are_listed(session: Session) -> None:
    for _ in range(MAX_RUNS + 4):
        finish_run(session, start_run(session, "nightly"))
    assert (
        len(gather_status(session, InMemoryKeyStore(), local_running=lambda: False).runs)
        == MAX_RUNS
    )


def test_switched_on_models_and_routes_are_listed_and_the_key_is_never_shown(
    session: Session,
) -> None:
    store = InMemoryKeyStore()
    store.set(api_key_name("claude-haiku"), SECRET)
    html = web(session, store).get("/status").text
    assert "claude-haiku" in html and "extract" in html and "score" in html
    # The page's random form token can contain "sk-" by chance, which failed a CI run (CH-250).
    token = re.search(r'name="csrf" value="([^"]+)"', html)
    assert token
    assert SECRET not in html and "sk-" not in html.replace(token.group(1), "")


def test_the_budget_comes_from_settings(session: Session) -> None:
    save_settings(Settings(monthly_budget_usd=7.5))
    assert "of $7.50 this month" in web(session).get("/status").text


def test_a_models_problem_is_shown_not_raised(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("keychain locked")

    monkeypatch.setattr("careerhub.web.status_view.with_catalog", broken)
    html = web(session).get("/status").text
    assert "Models could not be read (RuntimeError)." in html and 'role="alert"' in html
    assert "keychain locked" not in html


def test_hostile_names_are_escaped_and_reading_changes_nothing(session: Session) -> None:
    session.add(
        Source(kind="greenhouse", name="<script>alert(1)</script>", url="u", status="approved")
    )
    session.commit()
    c = web(session)
    html = c.get("/status").text
    assert "<script>alert" not in html and "&lt;script&gt;" in html
    # two forms: "End this session", and "Stop using" for the one source (CH-240)
    assert session.query(Source).count() == 1 and html.count("<form") == 2


def test_run_and_fetch_times_are_local_not_utc(session: Session) -> None:
    """Bug CH-193: System status showed run and fetch times in UTC."""
    save_settings(Settings(timezone="Asia/Tokyo"))
    run = start_run(session, "fetch")
    finish_run(session, run, "ok")
    view = gather_status(session, InMemoryKeyStore(), local_running=lambda: False)
    assert view.runs and "UTC" not in view.runs[0].started


def test_the_last_runs_problems_and_notes_show_even_when_it_succeeded(session: Session) -> None:
    """CH-238: a scheduled run's problems were only printed, so nobody saw them."""
    older = start_run(session, "nightly")
    save_messages(session, older, ["an older problem"], [])
    finish_run(session, older)
    run = start_run(session, "nightly")
    problems = ["scoring skipped: no usable model for 'score'", "source <b>Acme</b> failed: X"]
    save_messages(session, run, problems, ["Globex: all 7 jobs closed"])
    finish_run(session, run)
    start_run(session, "nightly")  # one still running says nothing yet
    finish_run(session, start_run(session, "eval"))  # not a nightly or midday run
    with only_run():
        html = web(session).get("/status").text
    assert "Problems from the last run" in html and "scoring skipped" in html
    assert "source &lt;b&gt;Acme&lt;/b&gt; failed" in html and "all 7 jobs closed" in html
    assert "an older problem" not in html
    assert check_page(html) == []


def test_a_failed_run_never_says_no_problems(session: Session) -> None:
    start_run(session, "nightly")
    close_interrupted_runs(session, "nightly")  # cut off, so nothing could be saved with it
    html = web(session).get("/status").text
    assert "run failed: interrupted" in html and "No problems." not in html


def test_a_run_from_before_problems_were_kept_says_so(session: Session) -> None:
    finish_run(session, start_run(session, "nightly"))
    html = web(session).get("/status").text
    assert "Not recorded" in html and "No problems." not in html


def test_a_clean_run_says_no_problems(session: Session) -> None:
    run = start_run(session, "refresh")
    save_messages(session, run, [], [])
    finish_run(session, run)
    html = web(session).get("/status").text
    assert "No problems." in html and "Refresh run," in html and "Also worth knowing" not in html


def test_saved_messages_are_bounded(session: Session) -> None:
    run = start_run(session, "nightly")
    save_messages(session, run, ["x" * 5000] * 200, [])
    assert run.problems is not None
    assert len(run.problems) == MAX_LINES and len(run.problems[0]) == MAX_LINE


def test_a_midday_run_does_not_hide_the_nights_problems(session: Session) -> None:
    """CH-320: after a refresh the page said "No problems", whatever the night had said."""
    night = start_run(session, "nightly")
    save_messages(session, night, ["the resume could not be read into facts"], [])
    finish_run(session, night)
    midday = start_run(session, "refresh")
    save_messages(session, midday, [], [])
    finish_run(session, midday)
    html = web(session).get("/status").text
    assert "Refresh run," in html and "No problems." not in html
    assert "the resume could not be read into facts" in html and "Nightly run, " in html
