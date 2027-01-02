"""A short outage doesn't end the night, and thinking leaves room for the answer (CH-318)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import test_pipeline
from pydantic import BaseModel
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from careerhub import pipeline
from careerhub.core.models import Base
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.settings import Settings
from careerhub.llm import LLMRequest, LLMResponse, PrivacyTier, Router
from careerhub.llm.catalog import shown_route, with_catalog, without_key
from careerhub.llm.cost import BudgetExceeded
from careerhub.llm.fake import FakeProvider
from careerhub.llm.providers import (
    THINKING_ROOM,
    AnthropicProvider,
    GoogleProvider,
    LocalProvider,
    OpenAIProvider,
    ProviderError,
    UnusableReply,
)
from careerhub.llm.router import (
    BENCH_SECONDS,
    MAX_BENCH_WAITS,
    SERVER_WAIT_SECONDS,
    DailyLimitReached,
)
from careerhub.llm.validated import ValidationFailed, complete_validated
from careerhub.modules.jobs.rank_evals import LabeledPosting, run_ranking_eval
from careerhub.pipeline import run_nightly, run_refresh
from careerhub.profile.models import HardConstraints, Preferences, ProfileDoc
from careerhub.profile.rubric import Criterion, Rubric

env = test_pipeline.env


class Answer(BaseModel):
    """A small schema."""

    n: int


class Clock:
    """A clock that only moves when something waits."""

    def __init__(self) -> None:
        self.now = 0.0
        self.waits: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


class Outage(FakeProvider):
    """Fails until `until` on the clock, and then answers."""

    def __init__(self, clock: Clock, until: float, status: int | None = 503) -> None:
        super().__init__("m", replies=['{"n": 1}'])
        self.clock, self.until, self.status = clock, until, status

    def complete(self, request: LLMRequest) -> LLMResponse:
        if self.clock.now < self.until:
            raise ProviderError("m: down", "HTTP 503", self.status)
        return super().complete(request)


def read_all(router: Router, routes: list[str], count: int, patient: bool = True) -> int:
    """Ask `count` questions, as the nightly run reads postings; return how many were answered."""
    router.patient = patient
    answered = 0
    for number in range(count):
        request = LLMRequest(f"posting {number}", PrivacyTier.PUBLIC, essential=True)
        try:
            complete_validated(router, request, Answer, routes)
        except ProviderError:
            continue
        answered += 1
    return answered


@pytest.mark.parametrize("status", [503, None])
def test_a_short_outage_costs_a_few_postings_not_the_night(status: int | None) -> None:
    clock = Clock()
    router = Router([Outage(clock, 300, status)], sleep=clock.sleep, clock=lambda: clock.now)
    assert read_all(router, ["m"], 100) >= 97
    assert BENCH_SECONDS <= clock.now < BENCH_SECONDS + 100


def test_a_model_that_stays_down_does_not_hold_the_run() -> None:
    clock = Clock()
    router = Router([Outage(clock, 1e9)], sleep=clock.sleep, clock=lambda: clock.now)
    assert read_all(router, ["m"], 200) == 0
    assert clock.now < (MAX_BENCH_WAITS + 1) * BENCH_SECONDS


def test_a_rejected_key_a_question_and_a_second_model_never_wait() -> None:
    clock = Clock()
    router = Router([Outage(clock, 1e9, 401)], sleep=clock.sleep, clock=lambda: clock.now)
    assert read_all(router, ["m"], 20) == 0 and clock.waits == []
    router = Router([Outage(clock, 1e9, None)], sleep=clock.sleep, clock=lambda: clock.now)
    assert read_all(router, ["m"], 20, patient=False) == 0 and clock.waits == []
    other = FakeProvider("other", replies=['{"n": 2}'])
    router = Router([Outage(clock, 1e9, None), other], sleep=clock.sleep, clock=lambda: clock.now)
    assert read_all(router, ["m", "other"], 20) == 20 and clock.waits == []


def test_one_server_error_is_tried_again() -> None:
    clock = Clock()
    router = Router([Outage(clock, 5)], sleep=clock.sleep, clock=lambda: clock.now)
    assert read_all(router, ["m"], 1) == 1 and clock.waits == [SERVER_WAIT_SECONDS]


@pytest.mark.parametrize(
    ("model", "effort"),
    [
        ("claude-haiku-5-5", "low"),
        ("claude-sonnet-5-5", "low"),
        ("claude-haiku-4-5", None),
        ("claude-3-5-haiku-latest", None),
    ],
)
def test_claude_is_asked_for_little_thought_with_room_for_it(
    model: str, effort: str | None
) -> None:
    sent: list[dict[str, Any]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"content": [{"type": "text", "text": "ok"}]})

    client = httpx.Client(transport=httpx.MockTransport(reply))
    request = LLMRequest("x", PrivacyTier.PUBLIC, max_tokens=900)
    AnthropicProvider("a", model, "K", client=client).complete(request)
    assert sent[0]["max_tokens"] == 900 + (THINKING_ROOM if effort else 0)
    assert sent[0].get("output_config") == ({"effort": effort} if effort else None)


def test_only_models_that_think_get_room_for_it() -> None:
    sent: list[dict[str, Any]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={})

    client = httpx.Client(transport=httpx.MockTransport(reply))
    request = LLMRequest("x", PrivacyTier.PUBLIC, max_tokens=900)
    for provider in (
        GoogleProvider("g", "gemini", "K", client=client),
        OpenAIProvider("o", "gpt", "K", client=client),
        LocalProvider("l", "llama", client=client),
        OpenAIProvider("c", "own", "K", client=client, base_url="https://llm.example.org/v1"),
    ):
        with pytest.raises(ProviderError):
            provider.complete(request)
    assert sent[0]["generationConfig"]["maxOutputTokens"] == 900 + THINKING_ROOM
    openai, local, custom = sent[1:]
    assert openai["max_completion_tokens"] == 900 + THINKING_ROOM
    assert custom["max_completion_tokens"] == 900
    assert local["max_tokens"] == 900  # the name that every version of Ollama knows (CH-376)


def test_jobs_wait_to_be_scored_until_a_model_has_read_them(env: Any) -> None:
    engine, _ = env
    keyless = {"name": "keyless", "kind": "google", "model": "g", "trains_on_data": True}
    raw = {"providers": [{"name": "local", "kind": "local", "model": "m"}, keyless]}
    routes = {"extract": ["keyless"], "score": ["local"]}
    unread = Settings.model_validate({**raw, "model_routes": routes})
    client = test_pipeline.handler()
    first = run_nightly(engine, InMemoryKeyStore(), unread, client, test_pipeline.NOW)
    assert first.scored == 0 and any("understanding skipped" in p for p in first.problems)
    both = {"extract": ["local"], "score": ["local"]}
    read = Settings.model_validate({**raw, "model_routes": both})
    assert run_nightly(engine, InMemoryKeyStore(), read, client, test_pipeline.NOW).scored > 0


def test_the_ranking_eval_uses_your_rules_as_the_night_does() -> None:
    """A citizens-only job labeled "great" is hidden at night, so the eval must say so."""
    case = LabeledPosting(
        id="1",
        company="Acme",
        title="Engineer",
        text="US citizens only.",
        label="great",
        reason="r",
    )
    fields = '{"work_authorization": "us_citizen_required"}'
    score = '{"criteria": [{"name": "field", "score": 9, "reason": "r"}], "explanation": "x"}'
    rubric = Rubric(version=1, criteria=[Criterion(name="field", weight=1, description="d")])

    def report(preferences: Preferences | None) -> Any:
        model = FakeProvider("m", replies=[fields, score])
        doc = ProfileDoc(name="Jane Sample")
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        return run_ranking_eval(
            Session(engine),
            Router([model]),
            [case],
            doc,
            rubric,
            HardConstraints(),
            ["m"],
            ["m"],
            preferences,
        )

    assert report(Preferences(work_authorization="needs_sponsorship")).great_filtered_out == ["1"]
    assert report(Preferences(work_authorization="us_citizen")).great_filtered_out == []


def test_an_empty_account_is_not_waited_for() -> None:
    clock = Clock()

    def broke(_: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"code": "insufficient_quota"}})

    client = httpx.Client(transport=httpx.MockTransport(broke))
    provider = OpenAIProvider("o", "gpt", "K", client=client)
    router = Router([provider], sleep=clock.sleep, clock=lambda: clock.now)
    assert read_all(router, ["o"], 20) == 0 and clock.waits == []
    assert "o: HTTP 429 (no credit)" in router.skipped


def test_a_midday_refresh_does_not_wait(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _ = env
    seen: list[bool] = []
    real = pipeline.build_router

    def build(*args: Any) -> Any:
        setup = real(*args)
        seen.append(setup.router.patient)
        routers.append(setup.router)
        return setup

    routers: list[Router] = []
    monkeypatch.setattr(pipeline, "build_router", build)
    client = test_pipeline.handler()
    for run in (pipeline.run_refresh, run_nightly):
        run(engine, InMemoryKeyStore(), test_pipeline.SETTINGS, client, test_pipeline.NOW)
    assert [router.patient for router in routers] == [False, True] and seen == [False, False]


@pytest.mark.parametrize("bad", [529, 200])
def test_a_forbidden_second_model_does_not_end_scoring_at_the_first_hiccup(
    env: Any, monkeypatch: pytest.MonkeyPatch, bad: int
) -> None:
    """CH-319: one failed answer sent the job on to it, and its refusal stopped the night."""
    cloud = {"kind": "openai", "model": "x", "input_per_mtok": 0, "output_per_mtok": 0}
    raw = {
        "providers": [
            {"name": "good", "trains_on_data": False, **cloud},
            {"name": "mine", "trains_on_data": True, **cloud},
        ],
        "model_routes": {"extract": ["good"], "score": ["good", "mine"]},
    }
    store = InMemoryKeyStore()
    store.set("api-key-good", "k")
    store.set("api-key-mine", "k")
    postings = [
        {**test_pipeline.BOARD["jobs"][0], "id": n, "title": f"ML Engineer {n}", "content": f"{n}"}
        for n in range(1, 6)
    ]
    scoring: list[int] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json={"jobs": postings})
        text = test_pipeline.EXTRACT
        if b"using a rubric" in request.content:
            scoring.append(1)
            if len(scoring) <= 2:
                return httpx.Response(bad, json={"choices": [{"message": {"content": "no"}}]})
            text = test_pipeline.SCORE
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    settings = Settings.model_validate(raw)
    report = run_nightly(env[0], store, settings, client, test_pipeline.NOW)
    assert report.scored == 4 and not any("may not see" in p for p in report.problems)
    assert any("may train on your data: mine" in note for note in report.notes)


def test_jobs_past_a_daily_limit_wait_for_tomorrow_and_are_no_failures(env: Any) -> None:
    """CH-320: a healthy night that reached Gemini's limit looked like a broken one."""
    local = {"kind": "local", "model": "m"}
    raw = {
        "providers": [{"name": "free", "requests_per_day": 2, **local}, {"name": "off", **local}],
        "model_routes": {"extract": ["free", "off"]},
    }
    raw["providers"][1]["base_url"] = "http://localhost:9"  # type: ignore[index]
    postings = [
        {**test_pipeline.BOARD["jobs"][0], "id": n, "title": f"ML Engineer {n}", "content": f"{n}"}
        for n in range(1, 6)
    ]

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json={"jobs": postings})
        if request.url.port == 9:
            raise httpx.ConnectError("not running")
        reply = {"choices": [{"message": {"content": test_pipeline.EXTRACT}}]}
        return httpx.Response(200, json=reply)

    client = httpx.Client(transport=httpx.MockTransport(handle))
    settings = Settings.model_validate(raw)
    report = run_nightly(env[0], InMemoryKeyStore(), settings, client, test_pipeline.NOW)
    assert report.extracted == 2
    assert any(note.startswith("3 jobs wait for tomorrow") for note in report.notes)
    refreshed = run_refresh(env[0], InMemoryKeyStore(), settings, client, test_pipeline.NOW)
    assert any(note.startswith("3 jobs wait for a later run") for note in refreshed.notes)
    assert not any("could not be" in problem for problem in report.problems)


def test_a_local_model_that_is_off_is_not_said_to_lack_a_key() -> None:
    mine = {"name": "mine", "kind": "openai", "model": "x"}
    routes = {"extract": ["local-8b", "mine"]}
    settings = Settings.model_validate({"providers": [mine], "model_routes": routes})
    setup = with_catalog(settings, InMemoryKeyStore(), lambda: False)
    keyless = without_key(setup.settings, InMemoryKeyStore())
    assert shown_route(setup, "extract", keyless) == "local-8b (not running) -> mine (no key)"


def _failing(name: str, error: Exception) -> FakeProvider:
    class Failing(FakeProvider):
        def complete(self, request: LLMRequest) -> LLMResponse:
            raise error

    return Failing(name)


DOWN = ProviderError("a: down", "HTTP 503", 503)
OVER, LIMIT = BudgetExceeded("over"), DailyLimitReached("a: daily limit", "daily limit")


@pytest.mark.parametrize(
    ("first", "then_bad_json", "all_answered"),
    [(DOWN, False, False), (OVER, False, False), (DOWN, True, False), (None, False, True)],
)
def test_an_empty_reply_after_a_model_that_was_away_says_so(
    first: Exception | None, then_bad_json: bool, all_answered: bool
) -> None:
    """CH-320: only the last error was looked at, so the outage before it counted as a failure."""
    models = [_failing("a", first)] if first else []
    models.append(_failing("b", UnusableReply("b: blocked")))
    if then_bad_json:
        models.append(FakeProvider("c", replies=["no"]))
    request = LLMRequest("posting", PrivacyTier.PUBLIC)
    with pytest.raises((UnusableReply, ValidationFailed)) as raised:
        complete_validated(Router(models), request, Answer, [m.name for m in models])
    assert raised.value.all_answered is all_answered  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("errors", "raised"),
    [
        ((LIMIT, DOWN), DailyLimitReached),
        ((LIMIT, UnusableReply("b")), DailyLimitReached),
        ((LIMIT, OVER, DOWN), DailyLimitReached),
        ((LIMIT, OVER), BudgetExceeded),  # it alone can pause a step
        ((OVER, LIMIT), DailyLimitReached),
        ((OVER, DOWN), ProviderError),
    ],
)
def test_which_reason_is_given_when_no_model_can_answer(
    errors: tuple[Exception, ...], raised: type[Exception]
) -> None:
    models = [_failing(f"m{n}", error) for n, error in enumerate(errors)]
    request = LLMRequest("posting", PrivacyTier.PUBLIC)
    with pytest.raises((ProviderError, BudgetExceeded)) as caught:
        complete_validated(Router(models), request, Answer, [m.name for m in models])
    assert type(caught.value) is raised
    if raised is BudgetExceeded:
        assert caught.value.limit_reached_too  # type: ignore[union-attr]
