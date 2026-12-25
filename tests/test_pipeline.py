from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from careerhub import pipeline
from careerhub.core.migrate import migrate
from careerhub.core.models import (
    Assessment,
    InterestAnswer,
    Job,
    LLMCacheEntry,
    ProfileExtraction,
    RunLog,
)
from careerhub.core.secrets import InMemoryKeyStore, new_database_key
from careerhub.core.settings import Settings
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import approve_source, propose_source
from careerhub.pipeline import run_nightly

NOW = datetime(2026, 10, 21, 6, 0, tzinfo=UTC)
BOARD = {
    "jobs": [
        {
            "id": 1,
            "title": "ML Engineer, New Grad",
            "absolute_url": "https://example.com/1",
            "location": {"name": "Boston, MA"},
            "content": "Build ML systems.",
        },
        {
            "id": 2,
            "title": "Senior Sales Director",
            "absolute_url": "https://example.com/2",
            "location": {"name": "Dallas, TX"},
            "content": "Lead sales.",
        },
    ]
}
SETTINGS = Settings.model_validate(
    {
        "providers": [{"name": "local", "kind": "local", "model": "m"}],
        "model_routes": {"extract": ["local"], "score": ["local"]},
    }
)
TAILOR = json.dumps({"lead_with": ["Your ML project"], "gaps": [], "resume_suggestions": []})
FACTS = json.dumps({"skills": ["Python"], "courses": [{"title": "Intro", "grade": "A"}]})
EXTRACT = json.dumps({"level": "new_grad", "locations": ["Boston, MA"]})
SCORE = json.dumps(
    {"criteria": [{"name": "field", "score": 8, "reason": "fits"}], "explanation": "Good fit."}
)


def handler(board_status: int = 200, model_ok: bool = True, tokens: int = 0):  # type: ignore[no-untyped-def]
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(board_status, content=json.dumps(BOARD))
        if not model_ok:
            return httpx.Response(500)
        prompt = json.loads(request.content)["messages"][-1]["content"]
        if "Document type:" in prompt:
            text = FACTS
        elif "extract structured facts" in prompt:
            text = EXTRACT
        elif "tailor their job application" in prompt:
            text = TAILOR
        else:
            text = SCORE
        body = {
            "choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": tokens, "completion_tokens": 0},
        }
        return httpx.Response(200, content=json.dumps(body))

    return httpx.Client(transport=httpx.MockTransport(handle))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile" / "profile.md").write_text(
        "---\nname: Jane Sample\nskills: [Python]\n---\n"
    )
    (tmp_path / "profile" / "preferences.yaml").write_text(
        "hard_constraints:\n  excluded_title_words: [senior]\n"
    )
    (tmp_path / "profile" / "rubric.yaml").write_text(
        "version: 1\ncriteria:\n  - {name: field, weight: 1, description: d}\n"
    )
    (tmp_path / "profile" / "ready.json").write_text('{"since": "2026-10-01"}')  # scoring is on
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    with session_factory(engine)() as session:
        source = propose_source(
            session, "greenhouse", "Acme", "https://boards.greenhouse.io/acme", {"board": "acme"}
        )
        approve_source(session, source.id)
    return engine, tmp_path


def test_the_whole_pipeline_runs_and_writes_the_page(env: Any) -> None:
    engine, data = env
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    assert (report.sources_ok, report.new_jobs, report.extracted) == (
        1,
        2,
        1,
    )  # the Senior job is prefiltered
    assert (report.filtered_out, report.scored, report.problems) == (1, 1, [])
    page = (data / "shortlist" / "index.html").read_text(encoding="utf-8")
    assert "ML Engineer, New Grad" in page and "Good fit." in page
    assert "Senior Sales Director" not in page
    with session_factory(engine)() as session:
        run = session.scalars(select(RunLog)).one()
        assert (run.step, run.status, run.items_processed) == ("nightly", "succeeded", 1)
        rejected = session.scalars(
            select(Assessment).join(Job).where(Job.title.like("Senior%"))
        ).one()
        assert not rejected.filter_passed
    assert list((data / "backups").glob("careerhub-*.db"))


def test_a_rerun_adds_nothing_and_asks_the_model_nothing_new(env: Any) -> None:
    engine, _ = env
    run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    again = run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    assert (again.new_jobs, again.extracted, again.scored) == (0, 0, 0)


def test_when_every_source_fails_the_run_is_marked_failed_and_the_page_says_so(env: Any) -> None:
    engine, data = env
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(board_status=503), NOW)
    assert report.sources_failed == 1 and any("run failed" in p for p in report.problems)
    with session_factory(engine)() as session:
        assert session.scalars(select(RunLog)).one().status == "failed"
    assert "The last nightly run failed" in (data / "shortlist" / "index.html").read_text()


def test_one_failing_source_does_not_stop_the_others(env: Any) -> None:
    engine, _ = env
    with session_factory(engine)() as session:
        bad = propose_source(session, "greenhouse", "Bad", "https://boards.greenhouse.io/bad", {})
        approve_source(session, bad.id)  # no board in its config: always fails
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    assert (report.sources_ok, report.sources_failed, report.scored) == (1, 1, 1)
    with session_factory(engine)() as session:
        assert session.scalars(select(RunLog)).one().status == "succeeded"


def test_model_failures_skip_jobs_but_the_page_is_still_written(env: Any) -> None:
    engine, data = env
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(model_ok=False), NOW)
    assert report.scored == 0 and any("could not be understood" in p for p in report.problems)
    assert (data / "shortlist" / "index.html").exists()


def test_no_configured_models_skips_the_model_stages_and_says_so(env: Any) -> None:
    engine, _ = env
    report = run_nightly(engine, InMemoryKeyStore(), Settings(), handler(), NOW)
    assert report.new_jobs == 2 and report.scored == 0
    assert any("no usable model for 'extract'" in p for p in report.problems)
    assert any("no usable model for 'score'" in p for p in report.problems)


def test_a_missing_profile_skips_scoring_but_still_filters(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, data = env
    (data / "profile" / "rubric.yaml").unlink()
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    assert report.scored == 0 and report.filtered_out == 1
    assert any("rubric.yaml is missing" in p for p in report.problems)


def test_the_budget_pauses_model_work_but_not_the_run(env: Any) -> None:
    engine, _ = env
    paid = Settings.model_validate(
        {
            "monthly_budget_usd": 0.5,
            "providers": [
                {
                    "name": "cloud",
                    "kind": "openai",
                    "model": "m",
                    "trains_on_data": False,
                    "input_per_mtok": 1,
                    "output_per_mtok": 1,
                }
            ],
            "model_routes": {"extract": ["cloud"], "score": ["cloud"]},
        }
    )
    store = InMemoryKeyStore()
    store.set("api-key-cloud", "K")
    # Every call "uses" 1,000,000 tokens = $1; the essential ceiling is 2x the budget = $1.
    report = run_nightly(engine, store, paid, handler(tokens=1_000_000), NOW)
    assert any("budget" in p for p in report.problems) and report.scored == 0
    assert report.new_jobs == 2 and "index.html" in (report.shortlist_path or "")


def test_the_budget_stops_paid_scoring_but_not_free_reading(env: Any) -> None:
    """One stop paused both, so nothing new was read for the rest of the month."""
    engine, _ = env
    mixed = Settings.model_validate(
        {
            "monthly_budget_usd": 0,
            "providers": [
                {"name": "free", "kind": "local", "model": "m"},
                {"name": "paid", "kind": "openai", "model": "m", "trains_on_data": False,
                 "input_per_mtok": 1, "output_per_mtok": 1},
            ],
            "model_routes": {"extract": ["free"], "score": ["paid"]},
        }
    )  # fmt: skip
    store = InMemoryKeyStore()
    store.set("api-key-paid", "K")
    board = {"jobs": [{**BOARD["jobs"][0], "id": n, "title": f"ML Engineer {n}"} for n in range(4)]}
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(BOARD, "jobs", board["jobs"])
        report = run_nightly(engine, store, mixed, handler(), NOW)
    assert (report.extracted, report.scored) == (4, 0)
    assert report.problems.count("monthly budget reached: scoring paused") == 1
    assert not any("reading paused" in line for line in report.problems[:1])


def test_one_failure_of_a_free_model_does_not_pause_reading_over_budget(env: Any) -> None:
    engine, _ = env
    mixed = Settings.model_validate(
        {
            "monthly_budget_usd": 0,
            "providers": [
                {"name": "free", "kind": "local", "model": "m"},
                {"name": "paid", "kind": "openai", "model": "m", "trains_on_data": False,
                 "input_per_mtok": 1, "output_per_mtok": 1},
            ],
            "model_routes": {"extract": ["free", "paid"], "score": ["paid"]},
        }
    )  # fmt: skip
    store = InMemoryKeyStore()
    store.set("api-key-paid", "K")
    good = handler()

    def flaky(request: httpx.Request) -> httpx.Response:
        # The free model fails on the first posting only.
        if b"extract structured facts" in request.content and b"ML Engineer 0" in request.content:
            return httpx.Response(400)
        return good.send(request)

    jobs = [{**BOARD["jobs"][0], "id": n, "title": f"ML Engineer {n}"} for n in range(4)]
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(BOARD, "jobs", jobs)
        client = httpx.Client(transport=httpx.MockTransport(flaky))
        report = run_nightly(engine, store, mixed, client, NOW)
    assert report.extracted == 3
    assert not any("reading paused" in p and "profile" not in p for p in report.problems)
    assert "1 jobs could not be understood or scored" in report.problems


def test_hub_nightly_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from careerhub.cli import main

    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    assert main(["nightly"], InMemoryKeyStore()) == 0
    out = capsys.readouterr().out
    assert "Sources: 0 fetched, 0 failed" in out and "Shortlist:" in out
    assert (tmp_path / "shortlist" / "index.html").exists()


def test_tailoring_notes_are_written_for_the_shortlist_when_a_route_and_resume_exist(
    env: Any,
) -> None:
    engine, data = env
    (data / "inputs" / "resume").mkdir(parents=True)
    (data / "inputs" / "resume" / "resume.tex").write_text(
        r"\documentclass{article}\begin{document}Built ML tools.\end{document}"
    )
    settings = Settings.model_validate(
        {
            "providers": [{"name": "local", "kind": "local", "model": "m"}],
            "model_routes": {"extract": ["local"], "score": ["local"], "tailor": ["local"]},
        }
    )
    report = run_nightly(engine, InMemoryKeyStore(), settings, handler(), NOW)
    assert (report.scored, report.tailored, report.problems) == (1, 1, [])
    assert "Your ML project" in (data / "shortlist" / "index.html").read_text(encoding="utf-8")


def test_tailoring_is_silently_off_without_a_route_and_noted_without_a_resume(env: Any) -> None:
    engine, data = env
    quiet = run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    assert quiet.tailored == 0 and not any("tailor" in p for p in quiet.problems)
    settings = Settings.model_validate(
        {
            "providers": [{"name": "local", "kind": "local", "model": "m"}],
            "model_routes": {"extract": ["local"], "score": ["local"], "tailor": ["local"]},
        }
    )
    report = run_nightly(engine, InMemoryKeyStore(), settings, handler(), NOW)
    assert any("no resume" in p for p in report.problems)


def test_notes_are_shown_in_the_summary() -> None:
    from careerhub.pipeline import NightlyReport

    report = NightlyReport(notes=["Acme: all 7 jobs closed"])
    assert "Note: Acme: all 7 jobs closed" in report.summary()


def test_the_nightly_run_prunes_expired_saved_answers_and_reports_the_count(env: Any) -> None:
    engine, _ = env
    old = datetime(2025, 1, 1, tzinfo=UTC)
    with session_factory(engine)() as session:
        session.add(
            LLMCacheEntry(
                provider="p", model="m", prompt_hash="h", response_text="x", last_used_at=old
            )
        )
        session.commit()
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    assert report.cache_pruned == 1
    assert "Removed 1 expired saved answers." in report.summary()


def test_a_new_resume_is_read_into_pending_facts_once(env: Any) -> None:
    engine, data = env
    (data / "inputs" / "resume").mkdir(parents=True)
    (data / "inputs" / "resume" / "resume.txt").write_text("Built a Python tool.", encoding="utf-8")
    settings = Settings.model_validate(
        {
            "providers": [{"name": "local", "kind": "local", "model": "m"}],
            "model_routes": {
                "extract": ["local"],
                "score": ["local"],
                "profile_extract": ["local"],
            },
        }
    )
    first = run_nightly(engine, InMemoryKeyStore(), settings, handler(), NOW)
    assert first.profile_facts == 1 and "facts are waiting for review" in first.summary()
    again = run_nightly(engine, InMemoryKeyStore(), settings, handler(), NOW)
    assert again.profile_facts == 0
    with session_factory(engine)() as session:
        row = session.scalars(select(ProfileExtraction)).one()
        assert (row.kind, row.status, row.facts["skills"]) == ("resume", "pending", ["Python"])


def test_scoring_and_tailoring_wait_until_the_profile_is_switched_on(env: Any) -> None:
    engine, data = env
    (data / "profile" / "ready.json").unlink()
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    assert report.extracted == 1 and report.scored == 0 and report.tailored == 0
    assert any("scoring starts when your profile is ready" in n for n in report.notes)
    assert "Note: scoring starts" in report.summary()
    assert report.filtered_out == 1  # filtering still ran
    page = (data / "shortlist" / "index.html").read_text(encoding="utf-8")
    assert "Scoring starts when your profile is ready" in page


def test_a_prefiltered_job_is_never_sent_to_a_model(env: Any) -> None:
    engine, _ = env
    prompts: list[str] = []
    inner = handler()

    def spy(request: httpx.Request) -> httpx.Response:
        if request.url.host != "boards-api.greenhouse.io":
            prompts.append(json.loads(request.content)["messages"][-1]["content"])
        return inner._transport.handle_request(request)  # type: ignore[attr-defined,no-any-return]

    client = httpx.Client(transport=httpx.MockTransport(spy))
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, client, NOW)
    assert report.filtered_out == 1
    assert prompts and not any("Senior Sales Director" in p for p in prompts)


def test_extraction_reads_target_companies_first_then_the_newest() -> None:
    from careerhub.core.models import Company
    from careerhub.pipeline import extraction_order

    def make(id: int, company: str, day: int) -> Job:
        return Job(
            id=id,
            company=Company(name=company, name_key=company.lower()),
            first_seen_at=datetime(2026, 10, day, tzinfo=UTC),
        )

    jobs = [make(1, "Other", 25), make(2, "Acme", 1), make(3, "Acme", 20), make(4, "Other", 5)]
    ordered = extraction_order(jobs, {"acme"}, {})
    assert [j.id for j in ordered] == [3, 2, 1, 4]


def test_an_early_rejection_ends_when_the_preference_changes_even_if_no_model_answers(
    env: Any,
) -> None:
    """CH-223: the old reason must not stay on a job the current preferences allow."""
    engine, data = env
    run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    (data / "profile" / "preferences.yaml").write_text("hard_constraints: {}\n")
    run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(model_ok=False), NOW)
    with session_factory(engine)() as session:
        senior = session.scalars(
            select(Assessment).join(Job).where(Job.title.like("Senior%"))
        ).one()
        assert senior.filter_passed
        assert senior.filter_results["reasons"] == []
        assert not senior.filter_results.get("prefiltered")
        assert senior.fit_score is None  # allowed again, but still waiting to be read


@pytest.mark.parametrize(
    "reply",
    [
        {"choices": [{"message": {"content": None}}]},
        {"choices": [{"message": {"content": "{}"}}], "usage": None},
    ],
)
def test_a_null_field_in_a_model_reply_never_ends_the_run(env: Any, reply: dict[str, Any]) -> None:
    """Bug CH-227: one such reply stopped the run with a TypeError or AttributeError."""
    engine, _ = env

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json=BOARD)
        return httpx.Response(200, json=reply)

    client = httpx.Client(transport=httpx.MockTransport(handle))
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, client, NOW)
    assert not any("run failed" in problem for problem in report.problems)


def test_new_preferences_apply_even_when_an_edited_posting_cannot_be_read_again(env: Any) -> None:
    """Bug CH-228: a failed re-read left the old filter result, so an exclusion did nothing."""
    engine, folder = env
    run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    (folder / "profile" / "preferences.yaml").write_text(
        "hard_constraints:\n  excluded_title_words: [ml engineer]\n"
    )
    with session_factory(engine)() as session:
        saved = session.scalars(select(Job).where(Job.title.startswith("ML"))).one()
        saved.raw_text = "Edited posting."
        session.commit()
        job_id = saved.id

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            edited = [{**row, "content": "Edited posting."} for row in BOARD["jobs"]]
            return httpx.Response(200, json={"jobs": edited})
        return httpx.Response(500)

    client = httpx.Client(transport=httpx.MockTransport(handle))
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, client, NOW)
    assert any("could not be understood" in problem for problem in report.problems)
    with session_factory(engine)() as session:
        result = session.scalars(select(Assessment).where(Assessment.job_id == job_id)).one()
        assert not result.filter_passed


def test_the_runs_problems_and_notes_are_kept_with_it(env: Any) -> None:
    engine, folder = env
    (folder / "backups").write_text("a file where the folder should be")  # so the backup fails too
    settings = Settings()
    report = run_nightly(engine, InMemoryKeyStore(), settings, handler(), NOW)
    assert any("no usable model" in problem for problem in report.problems)
    with session_factory(engine)() as session:
        run = session.scalars(select(RunLog)).one()
        assert run.status == "succeeded"
        assert run.problems == report.problems and run.notes == report.notes
        assert any("backup failed" in problem for problem in run.problems)


def test_an_empty_shortlist_is_explained(env: Any, tmp_path: Path) -> None:
    engine, folder = env
    (folder / "profile" / "preferences.yaml").write_text(
        "hard_constraints:\n  excluded_title_words: [engineer, director]\n"
    )
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    assert any("removed all 2 open jobs" in note for note in report.notes)
    empty = open_engine(tmp_path / "empty.db", new_database_key())
    migrate(empty)
    report = run_nightly(empty, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    assert "no job source is approved yet; approve one on System status" in report.notes


def test_the_nightly_run_picks_and_the_midday_refresh_does_not(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _ = env
    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(pipeline, "pick_for", lambda session, *rest: seen.append(rest))
    run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    assert len(seen) == 1 and seen[0][1:] == ([], 1, 55)
    pipeline.run_refresh(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    assert len(seen) == 1


def test_a_confirmed_interest_is_used_in_scoring_like_a_stated_one(env: Any) -> None:
    engine, _ = env
    with session_factory(engine)() as session:
        session.add(InterestAnswer(topic="marine robotics", confirmed=True))
        session.add(InterestAnswer(topic="ad tech", confirmed=False))
        session.commit()
    prompts: list[str] = []
    inner = handler()

    def handle(request: httpx.Request) -> httpx.Response:
        prompts.append(request.content.decode())
        return inner._transport.handle_request(request)

    client = httpx.Client(transport=httpx.MockTransport(handle))
    run_nightly(engine, InMemoryKeyStore(), SETTINGS, client, NOW)
    assert any("Interests: marine robotics" in prompt for prompt in prompts)
    assert not any("ad tech" in prompt for prompt in prompts)


def test_a_typo_in_the_rubric_stops_scoring_only(env: Any) -> None:
    engine, data = env
    (data / "profile" / "rubric.yaml").write_text(
        "version: 1\ncriteria:\n  - {name: field, wieght: 1, description: d}\n"
    )
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    assert (report.extracted, report.filtered_out, report.scored) == (1, 1, 0)
    assert any("rubric.yaml" in p and "wieght" in p for p in report.problems)


def test_a_score_model_that_may_not_see_the_data_does_not_stop_reading(env: Any) -> None:
    """CH-286: the whole night used to end at the first posting."""
    engine, _ = env
    trains = {"name": "free", "kind": "openai", "model": "x", "trains_on_data": True}
    settings = Settings.model_validate(
        {
            "providers": [
                {"name": "local", "kind": "local", "model": "m"},
                {**trains, "input_per_mtok": 0, "output_per_mtok": 0},
            ],
            "model_routes": {"extract": ["local"], "score": ["free"]},
        }
    )
    store = InMemoryKeyStore()
    store.set("api-key-free", "k")
    postings = [
        {**BOARD["jobs"][0], "id": n, "title": f"ML Engineer {n}", "content": f"Build {n}."}
        for n in range(1, 5)
    ]

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json={"jobs": postings})
        return httpx.Response(200, json={"choices": [{"message": {"content": EXTRACT}}]})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    report = run_nightly(engine, store, settings, client, NOW)
    assert (report.extracted, report.scored) == (4, 0)
    assert [p for p in report.problems if "check model_routes" in p] == [
        "scoring skipped: a 'score' provider may not see this data; check model_routes"
    ]


def test_a_typo_in_the_companies_file_is_reported(env: Any) -> None:
    engine, data = env
    (data / "targets.yaml").write_text("targets:\n  - {nme: Acme, enabled: true}\n")
    report = run_nightly(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    assert report.scored == 1
    assert any("targets.yaml has invalid entries" in problem for problem in report.problems)
