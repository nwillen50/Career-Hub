"""A job no model can score, or write notes for, is not paid for every night (CH-319)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import test_pipeline

from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.settings import Settings
from careerhub.modules.jobs import tries
from careerhub.pipeline import NightlyReport, run_nightly

env = test_pipeline.env
START = datetime(2026, 10, 20, 4, 5, tzinfo=UTC)
ALL_ROUTES = {"extract": ["local"], "score": ["local"], "tailor": ["local"]}
SETTINGS = Settings.model_validate(
    {"providers": [{"name": "local", "kind": "local", "model": "m"}], "model_routes": ALL_ROUTES}
)


class Nights:
    """Runs nights on a clock of their own, with a model whose answers can be made unusable."""

    def __init__(self, engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.engine, self.now, self.broken, self.status = engine, START, "", 200
        self.asked = {"score": 0, "tailor": 0}
        monkeypatch.setattr(tries, "utcnow", lambda: self.now)
        self.good = test_pipeline.handler()

    def answer(self, request: httpx.Request) -> httpx.Response:
        reply = self.good.send(request)
        text = request.content.decode()
        if "greenhouse" in request.url.host or "extract structured facts" in text:
            return reply
        step = "tailor" if "tailor their job application" in text else "score"
        self.asked[step] += 1
        if self.broken != step:
            return reply
        body = {"choices": [{"message": {"content": "I can't do that."}}]}
        return httpx.Response(self.status, json=body)

    def run(self, settings: Settings = SETTINGS, after_hours: float = 24) -> NightlyReport:
        client = httpx.Client(transport=httpx.MockTransport(self.answer))
        report = run_nightly(self.engine, InMemoryKeyStore(), settings, client, self.now)
        self.now += timedelta(hours=after_hours)
        return report


@pytest.fixture
def nights(env: Any, monkeypatch: pytest.MonkeyPatch) -> Nights:
    return Nights(env[0], monkeypatch)


def test_a_job_that_fails_every_night_is_asked_once_a_week_after_three(nights: Nights) -> None:
    nights.broken = "score"
    asked = []
    for _ in range(12):
        before = nights.asked["score"]
        report = nights.run()
        asked.append(nights.asked["score"] > before)
        assert report.scored == 0 and any("could not be" in p for p in report.problems)
    # three nights, then again a week after the third
    assert asked == [True] * 3 + [False] * 6 + [True] + [False] * 2
    nights.broken = ""
    assert sum(nights.run().scored for _ in range(7)) == 1  # when its week is over, and only once


def test_a_model_that_is_down_does_not_count_against_the_job(nights: Nights) -> None:
    nights.broken, nights.status = "score", 400
    for _ in range(5):
        nights.run()
    nights.broken = ""
    assert nights.run().scored == 1


def test_runs_by_hand_on_one_evening_count_once(nights: Nights) -> None:
    nights.broken = "score"
    for _ in range(5):
        nights.run(after_hours=0.5)
    nights.broken = ""
    assert nights.run().scored == 1


def _new_model(data: Path) -> Settings:
    providers = [
        {"name": "other", "kind": "local", "model": "m"},
        *SETTINGS.model_dump()["providers"],
    ]
    routes = {**ALL_ROUTES, "score": ["other"]}
    return Settings.model_validate({"providers": providers, "model_routes": routes})


def _new_rubric(data: Path) -> Settings:
    rubric = "version: 2\ncriteria:\n  - {name: field, weight: 1, description: other}\n"
    (data / "profile" / "rubric.yaml").write_text(rubric)
    return SETTINGS


def _new_skills(data: Path) -> Settings:
    text = "---\nname: Jane Sample\nskills: [Python, Rust, Kubernetes]\n---\n"
    (data / "profile" / "profile.md").write_text(text)
    return SETTINGS


@pytest.mark.parametrize("change", [_new_model, _new_rubric, _new_skills])
def test_a_changed_question_is_asked_at_once(
    env: Any, nights: Nights, change: Callable[[Path], Settings]
) -> None:
    nights.broken = "score"
    for _ in range(4):
        nights.run()
    nights.broken = ""
    assert nights.run(change(env[1])).scored == 1


def test_tailoring_that_keeps_failing_waits_too(env: Any, nights: Nights) -> None:
    folder = env[1] / "inputs" / "resume"
    folder.mkdir(parents=True)
    (folder / "resume.txt").write_text("Jane Sample. Built a Python project that sorts postings.")
    nights.broken = "tailor"
    for _ in range(3):
        assert any("could not be tailored" in p for p in nights.run().problems)
    before = nights.asked["tailor"]
    assert not any("tailored" in p for p in nights.run().problems)
    assert nights.asked["tailor"] == before


def test_a_better_model_that_was_away_is_asked_when_it_is_back(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad answer from one model says little while the next one on the route is out of reach."""
    now, back = [START], [False]
    monkeypatch.setattr(tries, "utcnow", lambda: now[0])
    good = test_pipeline.handler()
    providers = [{"name": n, "kind": "local", "model": n} for n in ("small", "big")]
    routes = {"extract": ["big"], "score": ["small", "big"]}
    settings = Settings.model_validate({"providers": providers, "model_routes": routes})

    def answer(request: httpx.Request) -> httpx.Response:
        text = request.content.decode()
        if "using a rubric" not in text:
            return good.send(request)
        if '"model":"small"' in text.replace(" ", ""):
            return httpx.Response(200, json={"choices": [{"message": {"content": "no"}}]})
        return good.send(request) if back[0] else httpx.Response(429)

    for night in range(5):
        back[0] = night == 4
        client = httpx.Client(transport=httpx.MockTransport(answer))
        report = run_nightly(env[0], InMemoryKeyStore(), settings, client, now[0])
        assert report.scored == int(back[0])
        now[0] += timedelta(days=1)
