"""The recommended models over a first month of nights (CH-353). Invented data, no network."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import httpx
import pytest
import test_pipeline
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from careerhub.core.models import Base, Job, RunLog, utcnow
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.settings import Settings, save_settings
from careerhub.core.storage import session_factory
from careerhub.llm import Router
from careerhub.llm.catalog import with_catalog
from careerhub.llm.commands import models_list
from careerhub.llm.fake import FakeProvider
from careerhub.llm.providers import ProviderError
from careerhub.modules.attention import attention_state
from careerhub.modules.conversation import ask
from careerhub.modules.jobs import tries
from careerhub.pipeline import run_nightly

env = test_pipeline.env

RECOMMENDED = Settings.model_validate(
    {
        "monthly_budget_usd": 5,
        "model_routes": {
            "extract": ["gemini-free", "local-8b"],
            "score": ["claude-haiku", "claude-sonnet"],
            "tailor": ["claude-haiku", "local-8b"],
            "profile_extract": ["claude-haiku", "local-8b"],
            "chat": ["claude-haiku", "local-8b"],
        },
    }
)


def keys() -> InMemoryKeyStore:
    store = InMemoryKeyStore()
    for name in ("claude-haiku", "claude-sonnet", "gemini-free"):
        store.set(f"api-key-{name}", "K")
    return store


def gemini_says(text: str) -> httpx.Response:
    parts = {"candidates": [{"content": {"parts": [{"text": text}]}}]}
    return httpx.Response(200, json=parts)


def claude_says(text: str) -> httpx.Response:
    usage = {"input_tokens": 1000, "output_tokens": 500}
    return httpx.Response(200, json={"content": [{"type": "text", "text": text}], "usage": usage})


def world(
    gemini: Callable[[], httpx.Response], claude: Callable[[str], httpx.Response]
) -> tuple[httpx.Client, list[str]]:
    """Return a client for one job board, Gemini and Claude (no Ollama), and the models called."""
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "boards-api.greenhouse.io":
            return httpx.Response(200, json=test_pipeline.BOARD)
        if host == "generativelanguage.googleapis.com":
            calls.append("gemini")
            return gemini()
        if host == "api.anthropic.com":
            calls.append("claude")
            return claude(json.loads(request.content)["messages"][0]["content"])
        raise httpx.ConnectError("not running")

    return httpx.Client(transport=httpx.MockTransport(handle)), calls


def good_claude(prompt: str) -> httpx.Response:
    return claude_says(test_pipeline.FACTS if "Document type:" in prompt else test_pipeline.SCORE)


@pytest.mark.parametrize(
    "reply",
    [
        json.dumps({"job": {"level": "senior", "years_experience_min": 8}}),
        "{}",
    ],
)
def test_a_reading_without_any_of_the_fields_is_not_saved_as_the_facts(
    env: Any, reply: str
) -> None:
    """As for a resume (CH-336) and notes (CH-338): such an answer must be asked again."""
    engine, _ = env
    replies = [reply, json.dumps({"level": "senior", "years_experience_min": 8})]
    client, _calls = world(lambda: gemini_says(replies.pop(0) if replies else reply), good_claude)
    for _night in range(2):
        run_nightly(engine, keys(), RECOMMENDED, client, test_pipeline.NOW)
    with session_factory(engine)() as session:
        job = session.scalars(select(Job).where(Job.title.like("ML%"))).one()
        assert job.structured_fields["fields"]["level"] == "senior"
        assert job.structured_fields["fields"]["years_experience_min"] == 8


@pytest.mark.parametrize("expired", ["gemini", "claude"])
def test_a_night_in_which_a_dead_key_stopped_all_work_is_not_a_success(
    env: Any, expired: str
) -> None:
    engine, _ = env
    dead = httpx.Response(401, json={"error": {"message": "expired"}})
    client, _calls = world(
        lambda: dead if expired == "gemini" else gemini_says(test_pipeline.EXTRACT),
        lambda prompt: dead if expired == "claude" else good_claude(prompt),
    )
    report = run_nightly(engine, keys(), RECOMMENDED, client, test_pipeline.NOW)
    assert report.new_jobs == 2 and report.scored == 0
    assert report.extracted == (0 if expired == "gemini" else 1)
    with session_factory(engine)() as session:
        status = session.scalars(select(RunLog.status)).one()
        assert (status, attention_state(session).error) == ("failed", True)


def test_a_model_with_no_free_quota_at_all_is_not_told_as_used_up_today(env: Any) -> None:
    """Google answers so for a model that left the free tier: tomorrow never helps."""
    engine, _ = env
    refusal = {
        "error": {
            "code": 429,
            "message": "You exceeded your current quota. limit: 0, model: gemini-x",
            "details": [
                {"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}
            ],
        }
    }
    client, _calls = world(lambda: httpx.Response(429, json=refusal), good_claude)
    report = run_nightly(engine, keys(), RECOMMENDED, client, test_pipeline.NOW)
    assert not [line for line in report.notes + report.problems if "tomorrow" in line]


def test_a_resume_no_model_can_read_is_not_paid_for_every_night(env: Any) -> None:
    engine, data = env
    folder = data / "inputs" / "resume"
    folder.mkdir(parents=True)
    (folder / "resume.txt").write_text("Built a robot at Example University.")

    def claude(prompt: str) -> httpx.Response:
        if "Document type:" in prompt:
            asked.append(prompt)
            return claude_says("I can't help with that.")
        return claude_says(test_pipeline.SCORE)

    asked: list[str] = []
    client, _calls = world(lambda: gemini_says(test_pipeline.EXTRACT), claude)
    real = utcnow()
    with pytest.MonkeyPatch.context() as patch:
        for night in range(10):
            patch.setattr(tries, "utcnow", lambda night=night: real + timedelta(days=night))
            run_nightly(engine, keys(), RECOMMENDED, client, test_pipeline.NOW)
    # As for scoring and notes: three nights of two calls, then about once a week.
    assert 0 < len(asked) <= 8


def test_chat_with_a_rejected_key_does_not_say_try_again_later() -> None:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)

    class Dead(FakeProvider):
        def complete(self, request: Any) -> Any:
            raise ProviderError("m: HTTP 401", "HTTP 401 (key rejected)", 401)

    with Session(engine) as session:
        answer = ask(session, Router([Dead("m")]), ["m"], "Why this job?", "", "Jane Sample", [])
    assert not answer.ok and "later" not in answer.text


def test_models_list_shows_the_model_you_changed_to(
    env: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    override = {"claude-haiku": {"model": "claude-haiku-renamed", "input_per_mtok": 0.3}}
    save_settings(
        RECOMMENDED.model_copy(
            update=dict(
                preset_overrides=Settings.model_validate(
                    {"preset_overrides": override}
                ).preset_overrides
            )
        )
    )
    models_list(keys(), date(2026, 12, 31), lambda: False)
    assert "claude-haiku-renamed" in capsys.readouterr().out


def test_a_local_model_at_another_address_is_found_there(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def get(url: str, **_: Any) -> httpx.Response:
        asked.append(url)
        if ":1234" not in url:
            raise httpx.ConnectError("nothing here")
        return httpx.Response(200, json={"models": [], "data": []})

    monkeypatch.setattr("careerhub.llm.catalog.httpx.get", get)
    settings = Settings.model_validate(
        {"preset_overrides": {"local-8b": {"base_url": "http://localhost:1234/v1"}}}
    )
    assert "local-8b" in with_catalog(settings, InMemoryKeyStore()).active, asked
