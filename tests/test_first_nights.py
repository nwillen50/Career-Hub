"""Defects found by rehearsing the first real nights. Made-up data."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import test_pipeline

from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.settings import Settings
from careerhub.modules.jobs.scoring import profile_snapshot
from careerhub.pipeline import run_nightly
from careerhub.profile.changes import check
from careerhub.profile.files import load_preferences, load_profile_doc
from careerhub.profile.rubric import load_rubric

env = test_pipeline.env


def test_rules_edited_during_a_run_are_still_announced_as_a_reason_to_score_again(
    env: Any,
) -> None:
    engine, data = env
    (data / "inputs" / "resume").mkdir(parents=True)
    (data / "inputs" / "resume" / "resume.txt").write_text("Built a tool.")
    answers = test_pipeline.handler()

    def edit_while_it_runs(request: httpx.Request) -> httpx.Response:
        if b"You judge how well" in request.content:
            (data / "profile" / "preferences.yaml").write_text(
                "hard_constraints: {excluded_title_words: [senior], min_salary_usd: 90000}\n"
            )
        return answers.send(request)

    routes = {name: ("local",) for name in ("extract", "score", "tailor")}
    settings = test_pipeline.SETTINGS.model_copy(update={"model_routes": routes})
    client = httpx.Client(transport=httpx.MockTransport(edit_while_it_runs))
    run_nightly(engine, InMemoryKeyStore(), settings, client, test_pipeline.NOW)

    doc = load_profile_doc()
    assert doc is not None
    now = profile_snapshot(doc, None, load_preferences(), load_rubric())
    announced = bool(check(now, 2, 5.0, save=False).reasons)  # as `hub profile show` says it
    again = run_nightly(engine, InMemoryKeyStore(), settings, answers, test_pipeline.NOW)
    assert (announced, again.scored) == (True, 1)


def test_the_local_model_still_tailors_when_the_budget_pauses_scoring(env: Any) -> None:
    """docs/model-setup.md: over budget, "tailoring and profile extraction use the local model"."""
    engine, data = env
    (data / "inputs" / "resume").mkdir(parents=True)
    (data / "inputs" / "resume" / "resume.txt").write_text("Built a tool.")
    paid = {
        "name": "paid", "kind": "openai", "model": "m", "trains_on_data": False,
        "input_per_mtok": 1, "output_per_mtok": 1,
    }  # fmt: skip
    routes = {"extract": ["local"], "score": ["paid"], "tailor": ["paid", "local"]}
    raw = {"providers": [{"name": "local", "kind": "local", "model": "m"}, paid]}
    settings = Settings.model_validate({**raw, "monthly_budget_usd": 0.5, "model_routes": routes})
    store = InMemoryKeyStore()
    store.set("api-key-paid", "K")
    more = {**test_pipeline.BOARD["jobs"][0], "id": 3, "title": "Data Engineer, New Grad"}
    board = [*test_pipeline.BOARD["jobs"], more]
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(test_pipeline.BOARD, "jobs", board)
        client = test_pipeline.handler(tokens=1_000_000)  # one call costs $1, all there is
        report = run_nightly(engine, store, settings, client, test_pipeline.NOW)
    assert "monthly budget reached: scoring paused" in report.problems and report.scored == 1
    assert report.tailored == 1
