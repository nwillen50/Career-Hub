"""Odd replies and long outages: what the router benches, counts, and bills (bug CH-227)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from careerhub.core.migrate import migrate
from careerhub.core.models import LLMUsage
from careerhub.core.secrets import InMemoryKeyStore, new_database_key
from careerhub.core.settings import Settings
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import Destination, LLMRequest, PrivacyTier
from careerhub.llm.commands import models_check
from careerhub.llm.cost import CostLog, Price
from careerhub.llm.fake import FakeProvider
from careerhub.llm.providers import (
    AnthropicProvider,
    GoogleProvider,
    OpenAIProvider,
    ProviderError,
    UnusableReply,
)
from careerhub.llm.router import (
    BENCH_AFTER,
    BENCH_AFTER_REFUSALS,
    BENCH_SECONDS,
    DailyLimitReached,
    RateLimit,
    Router,
)

ASK = LLMRequest(prompt="a posting", tier=PrivacyTier.PUBLIC)
PROVIDERS = {"openai": OpenAIProvider, "google": GoogleProvider, "anthropic": AnthropicProvider}
GOOD = {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
#: Gemini spent its whole output limit thinking, so there is no text.
NO_TEXT = {
    "candidates": [{"content": {"role": "model"}, "finishReason": "MAX_TOKENS"}],
    "usageMetadata": {"promptTokenCount": 1_000_000, "thoughtsTokenCount": 1_000_000},
}


class Server:
    """Replies with each (status, body) in turn, repeating the last, and counts the requests."""

    def __init__(self, *replies: tuple[int, Any]) -> None:
        self.replies = replies
        self.requests = 0

    def provider(self, kind: str = "google") -> Any:
        client = httpx.Client(transport=httpx.MockTransport(self._reply))
        return PROVIDERS[kind]("m", "model", "key", client=client)

    def _reply(self, _: httpx.Request) -> httpx.Response:
        status, body = self.replies[min(self.requests, len(self.replies) - 1)]
        self.requests += 1
        return httpx.Response(status, json=body)


@pytest.fixture
def sessions(tmp_path: Path) -> sessionmaker[Session]:
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)


def fail(router: Router, times: int) -> None:
    for _ in range(times):
        with pytest.raises(ProviderError):
            router.complete(ASK, "m")


@pytest.mark.parametrize(
    "kind, body",
    [
        ("openai", {"choices": [{"message": {"content": None}}]}),
        ("openai", {"choices": None}),
        ("openai", []),
        ("google", {"candidates": [None]}),
        ("google", {"candidates": [{"content": {"parts": ["text"]}}]}),
        ("google", {"candidates": [{"content": {"parts": [{"text": None}]}}]}),
        ("google", "text"),
        ("anthropic", {"content": None}),
        ("anthropic", {"content": [{"type": "text", "text": None}]}),
        ("anthropic", "text"),
        ("anthropic", {"content": [], "stop_reason": "refusal"}),
        ("openai", {"choices": [{"message": {"content": "  "}}]}),
    ],
)
def test_a_reply_without_text_is_a_provider_error_not_a_crash(kind: str, body: Any) -> None:
    with pytest.raises(UnusableReply):
        Server((200, body)).provider(kind).complete(ASK)


@pytest.mark.parametrize(
    "kind, body",
    [
        ("openai", {"choices": [{"message": {"content": "ok"}}], "usage": None}),
        ("openai", {"choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": None}}),
        ("google", {**GOOD, "usageMetadata": {"promptTokenCount": "many"}}),
        ("anthropic", {"content": [{"type": "text", "text": "ok"}], "usage": []}),
    ],
)
def test_a_good_answer_with_odd_usage_counts_still_works(kind: str, body: Any) -> None:
    answer = Server((200, body)).provider(kind).complete(ASK)
    assert (answer.text, answer.input_tokens, answer.output_tokens) == ("ok", 0, 0)


def test_gemini_thinking_is_counted_as_output() -> None:
    usage = {"promptTokenCount": 5, "candidatesTokenCount": 7, "thoughtsTokenCount": 11}
    answer = Server((200, {**GOOD, "usageMetadata": usage})).provider().complete(ASK)
    assert (answer.input_tokens, answer.output_tokens) == (5, 18)


def test_replies_without_text_are_billed_and_do_not_bench(
    sessions: sessionmaker[Session],
) -> None:
    server = Server(*[(200, NO_TEXT)] * BENCH_AFTER, (200, GOOD))
    costs = CostLog(sessions, 100.0, {"m": Price(1.0, 2.0)})
    router = Router([server.provider()], costs=costs)
    fail(router, BENCH_AFTER)
    assert costs.spent_this_month() == pytest.approx(3.0 * BENCH_AFTER)
    assert costs.calls_today("m") == BENCH_AFTER
    assert router.complete(ASK, "m").text == "ok"


def test_an_unknown_model_id_benches_like_any_provider_failure() -> None:
    server = Server((404, {}))
    fail(Router([server.provider()]), 50)
    assert server.requests == BENCH_AFTER


@pytest.mark.parametrize("reply", [(400, {}), (200, NO_TEXT)])
def test_many_refusals_in_a_row_bench_the_provider(reply: tuple[int, Any]) -> None:
    """An account with no credit answers 400 to everything; don't spend the day's quota on it."""
    clock = [0.0]
    server = Server(reply)
    router = Router([server.provider()], clock=lambda: clock[0])
    fail(router, 50)
    assert server.requests == BENCH_AFTER_REFUSALS
    clock[0] += BENCH_SECONDS + 1
    fail(router, 5)
    assert server.requests == BENCH_AFTER_REFUSALS + 1  # one test call, then benched again


def test_an_answer_between_refusals_starts_the_count_again() -> None:
    refused = [(400, {})] * (BENCH_AFTER_REFUSALS - 1)
    server = Server(*refused, (200, GOOD), *refused, (200, GOOD))
    router = Router([server.provider()])
    for _ in range(2):
        fail(router, BENCH_AFTER_REFUSALS - 1)
        assert router.complete(ASK, "m").text == "ok"


@pytest.mark.parametrize("with_costs", [True, False])
def test_the_daily_cap_resets_when_a_run_passes_midnight_pacific(
    sessions: sessionmaker[Session], with_costs: bool
) -> None:
    now = [datetime(2026, 12, 23, 7, 0, tzinfo=UTC)]  # 2 a.m. in New York, 11 p.m. Pacific
    router = Router(
        [FakeProvider("m", Destination.CLOUD)],
        costs=CostLog(sessions, 100.0) if with_costs else None,
        limits={"m": RateLimit(per_day=2)},
        now=lambda: now[0],
    )
    router.complete(ASK, "m")
    router.complete(ASK, "m")
    with sessions() as session:  # rows are stamped with the real clock; use the test's
        for row in session.scalars(select(LLMUsage)):
            row.created_at = now[0]
        session.commit()
    now[0] += timedelta(minutes=59)
    with pytest.raises(DailyLimitReached):
        router.complete(ASK, "m")
    now[0] += timedelta(minutes=2)
    assert router.complete(ASK, "m").text == "ok"


@pytest.mark.parametrize(
    "reply, code, shown",
    [
        (NO_TEXT, 0, "g: OK"),
        ({"error": {"message": "bad key"}}, 1, "g: FAILED reply had no usable text"),
    ],
)
def test_models_check_says_ok_when_a_model_only_had_room_to_think(
    sessions: sessionmaker[Session],
    capsys: pytest.CaptureFixture[str],
    reply: Any,
    code: int,
    shown: str,
) -> None:
    store = InMemoryKeyStore()
    store.set("api-key-g", "key")
    provider = {"name": "g", "kind": "google", "model": "m"}
    prices = {"input_per_mtok": 0, "output_per_mtok": 0}
    settings = Settings.model_validate({"providers": [{**provider, **prices}]})
    client = httpx.Client(transport=httpx.MockTransport(Server((200, reply))._reply))
    assert models_check(settings, store, sessions, client, lambda: False) == code
    assert shown in capsys.readouterr().out
