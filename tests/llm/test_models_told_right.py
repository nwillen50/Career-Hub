"""What a model's failure means is told, and treated, as what it is (CH-328). Mock replies only."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import test_pipeline
from pydantic import ValidationError

from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.settings import Settings
from careerhub.core.storage import session_factory
from careerhub.llm import LLMRequest, PrivacyTier, Router
from careerhub.llm.catalog import can_answer, load_catalog, shown_route, with_catalog
from careerhub.llm.commands import models_add
from careerhub.llm.cost import CostLog
from careerhub.llm.fake import FakeProvider
from careerhub.llm.providers import AnthropicProvider, GoogleProvider, ProviderError
from careerhub.llm.router import DailyLimitReached, RateLimit, blames_request
from careerhub.pipeline import run_nightly

env = test_pipeline.env
ASK = LLMRequest("x", PrivacyTier.PUBLIC)
MINE = {
    "name": "mine",
    "kind": "openai",
    "model": "m",
    "input_per_mtok": 1,
    "output_per_mtok": 1,
}


def _keys(**keys: str) -> InMemoryKeyStore:
    store = InMemoryKeyStore()
    for name, key in keys.items():
        store.set(f"api-key-{name.replace('_', '-')}", key)
    return store


def _client(status: int, body: dict[str, Any], seen: list[int] | None = None) -> httpx.Client:
    def answer(_: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(status)
        return httpx.Response(status, json=body)

    return httpx.Client(transport=httpx.MockTransport(answer))


@pytest.mark.parametrize(
    ("status", "message", "empty"),
    [
        (400, "Your credit balance is too low to access the Anthropic API.", True),
        (
            400,
            "You have reached your specified API usage limits. Access returns on 2027-02-01.",
            True,
        ),
        (400, "You have reached your specified workspace API usage limits.", True),
        (402, "There is a problem with your billing.", True),
        (400, "prompt is too long: 250000 tokens", False),
    ],
)
def test_an_empty_anthropic_account_is_no_refused_posting(
    status: int, message: str, empty: bool
) -> None:
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    provider = AnthropicProvider("a", "claude-haiku-5-5", "k", client=_client(status, body))
    with pytest.raises(ProviderError) as caught:
        provider.complete(ASK)
    assert caught.value.out_of_credit is empty and blames_request(caught.value) is not empty
    assert ("(no credit)" in caught.value.reason) is empty and message not in str(caught.value)


def _quota(name: str) -> dict[str, Any]:
    return {"error": {"code": 429, "details": [{"violations": [{"quotaId": name}]}]}}


def test_googles_used_up_day_waits_for_tomorrow_and_is_asked_once() -> None:
    seen: list[int] = []
    day = "GenerateRequestsPerDayPerProjectPerModel-FreeTier"
    now = [datetime(2026, 12, 28, 12, tzinfo=UTC)]
    waits: list[float] = []
    provider = GoogleProvider("g", "m", "k", client=_client(429, _quota(day), seen))
    router = Router([provider], sleep=waits.append, now=lambda: now[0])
    for _ in range(5):
        with pytest.raises(DailyLimitReached):
            router.complete(ASK, "g")
    assert seen == [429] and waits == []
    now[0] = datetime(2026, 12, 29, 12, tzinfo=UTC)  # a new quota day: it is tried again
    with pytest.raises(DailyLimitReached):
        router.complete(ASK, "g")
    assert seen == [429, 429]


def test_a_used_up_minute_is_still_waited_for() -> None:
    minute = _quota("GenerateRequestsPerMinutePerProjectPerModel-FreeTier")
    provider = GoogleProvider("g", "m", "k", client=_client(429, minute))
    waits: list[float] = []
    with pytest.raises(ProviderError) as caught:
        Router([provider], sleep=waits.append).complete(ASK, "g")
    assert waits and not isinstance(caught.value, DailyLimitReached)


def test_a_damaged_key_leaves_the_work_to_the_next_model(env: Any) -> None:
    keys = _keys(claude_haiku="sk-\u2026abc", claude_sonnet="ok")

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json=test_pipeline.BOARD)
        if request.url.path == "/api/tags":
            return httpx.Response(503)
        reading = b"extract structured facts" in request.content
        text = test_pipeline.EXTRACT if reading else test_pipeline.SCORE
        return httpx.Response(200, json={"content": [{"type": "text", "text": text}]})

    client = httpx.Client(transport=httpx.MockTransport(answer))
    report = run_nightly(env[0], keys, Settings(), client, test_pipeline.NOW)
    assert report.extracted and report.scored


@pytest.mark.parametrize("key", ["sk-\u2026abc", "sk-a b", "sk-a\nb"])
def test_a_shortened_key_is_not_saved(key: str, capsys: pytest.CaptureFixture[str]) -> None:
    store = InMemoryKeyStore()
    assert models_add(store, "anthropic", None, lambda _: key) == 1
    assert store.get("api-key-claude-haiku") is None
    said = capsys.readouterr().out
    assert "not a whole key" in said and key not in said


def test_an_address_with_a_bad_port_is_refused_by_the_settings() -> None:
    with pytest.raises(ValidationError, match="port"):
        Settings.model_validate({"providers": [{**MINE, "base_url": "https://x.example:80a/v1"}]})
    Settings.model_validate({"providers": [{**MINE, "base_url": "https://x.example:8443/v1"}]})


def test_a_preset_with_another_model_has_that_models_price() -> None:
    presets = {preset.name: preset for preset in load_catalog().presets}

    def price(preset: str, **override: Any) -> tuple[float | None, float | None]:
        settings = Settings.model_validate({"preset_overrides": {preset: override}})
        keys = _keys(claude_haiku="k", gemini_free="k")
        found = with_catalog(settings, keys, lambda: False).settings.providers
        one = next(p for p in found if p.name == preset)
        return one.input_per_mtok, one.output_per_mtok

    sonnet = presets["claude-sonnet"]
    assert price("claude-haiku", model=sonnet.model) == (
        sonnet.input_per_mtok,
        sonnet.output_per_mtok,
    )
    assert price("claude-haiku", model=f"{sonnet.model}-20261201") == (
        sonnet.input_per_mtok,
        sonnet.output_per_mtok,
    )
    # One the catalog doesn't know counts as the dearest, or the budget would never stop it.
    claudes = [p for p in presets.values() if p.kind == "anthropic"]
    dearest = max((p.input_per_mtok or 0, p.output_per_mtok or 0) for p in claudes)
    assert price("claude-haiku", model="claude-new-9") == dearest
    assert price("claude-haiku", model="claude-new-9", input_per_mtok=7, output_per_mtok=8) == (
        7,
        8,
    )
    assert price("gemini-free", model="gemini-new") == (0, 0)


def test_a_model_that_may_not_see_your_data_makes_no_task_ready() -> None:
    routes = {"score": ["mine"], "extract": ["mine"]}
    setup = with_catalog(
        Settings.model_validate({"providers": [MINE], "model_routes": routes}),
        _keys(mine="k"),
        lambda: False,
    )
    assert can_answer(setup, "extract", frozenset())
    assert not can_answer(setup, "score", frozenset())
    assert "may train on your data" in shown_route(setup, "score", frozenset())
    assert shown_route(setup, "extract", frozenset()) == "mine"


def test_two_runs_at_once_share_the_daily_limit(env: Any) -> None:
    sessions = session_factory(env[0])
    first, second = (
        Router(
            [FakeProvider("g", replies=["x"] * 20)],
            costs=CostLog(sessions, 5),
            limits={"g": RateLimit(None, 5)},
        )
        for _ in range(2)
    )
    first.complete(ASK, "g")
    for router in (second, first):
        with pytest.raises(DailyLimitReached):
            for _ in range(10):
                router.complete(ASK, "g")
    assert CostLog(sessions, 5).calls_today("g") == 5


def test_one_empty_answer_of_a_free_model_does_not_stop_the_tailoring(env: Any) -> None:
    engine, data = env
    (data / "inputs" / "resume").mkdir(parents=True)
    (data / "inputs" / "resume" / "r.md").write_text("Jane Sample\nPython projects, robotics.")
    first = test_pipeline.BOARD["jobs"][0]
    jobs = [{**first, "id": n, "title": f"Engineer {n}", "content": f"Thing {n}"} for n in range(4)]
    settings = Settings.model_validate(
        {
            "monthly_budget_usd": 0,
            "providers": [
                {"name": "local", "kind": "local", "model": "m"},
                {**MINE, "trains_on_data": False},
            ],
            "model_routes": {
                "extract": ["local"],
                "score": ["local"],
                "tailor": ["local", "mine"],
            },
        }
    )
    good, asked = test_pipeline.handler(), []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json={"jobs": jobs})
        if b"tailor their job application" in request.content:
            asked.append(1)
            if len(asked) == 1:
                return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})
        return good.send(request)

    client = httpx.Client(transport=httpx.MockTransport(answer))
    report = run_nightly(engine, _keys(mine="k"), settings, client, test_pipeline.NOW)
    assert report.tailored == 3
    assert not any("tailoring paused" in problem for problem in report.problems)
