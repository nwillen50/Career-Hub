from __future__ import annotations

import pytest

from careerhub.llm import (
    Destination,
    LLMRequest,
    LLMResponse,
    PrivacyTier,
    PrivacyViolation,
    Router,
    UnknownProvider,
)
from careerhub.llm.fake import FakeProvider
from careerhub.llm.providers import ProviderError
from careerhub.llm.router import BENCH_AFTER, BENCH_SECONDS, RATE_LIMIT_WAIT_SECONDS, RateLimit

LOCAL = Destination.LOCAL
CLOUD = Destination.CLOUD


def request(tier: PrivacyTier) -> LLMRequest:
    return LLMRequest(prompt="sample prompt", tier=tier)


def test_a_sensitive_call_to_a_cloud_model_is_refused() -> None:
    """The step 2 acceptance test (PRD): Sensitive data never reaches a cloud model."""
    cloud = FakeProvider("cloud", CLOUD)
    router = Router([cloud])
    with pytest.raises(PrivacyViolation):
        router.complete(request(PrivacyTier.SENSITIVE), "cloud")
    assert cloud.requests == []  # refused before the provider was ever called


@pytest.mark.parametrize("tier", list(PrivacyTier))
def test_local_models_may_see_every_tier(tier: PrivacyTier) -> None:
    local = FakeProvider("local", LOCAL)
    assert Router([local]).complete(request(tier), "local").text == "ok"


@pytest.mark.parametrize("tier", [PrivacyTier.PUBLIC, PrivacyTier.PERSONAL])
def test_cloud_models_may_see_public_and_personal(tier: PrivacyTier) -> None:
    cloud = FakeProvider("cloud", CLOUD)
    Router([cloud]).complete(request(tier), "cloud")
    assert len(cloud.requests) == 1


def test_a_provider_that_trains_on_data_never_sees_personal_data() -> None:
    trainer = FakeProvider("trainer", CLOUD, trains_on_data=True)
    router = Router([trainer])
    with pytest.raises(PrivacyViolation, match="train"):
        router.complete(request(PrivacyTier.PERSONAL), "trainer")
    router.complete(request(PrivacyTier.PUBLIC), "trainer")  # public is fine
    assert len(trainer.requests) == 1


def test_a_refusal_never_falls_back_to_another_provider() -> None:
    cloud, local = FakeProvider("cloud", CLOUD), FakeProvider("local", LOCAL)
    with pytest.raises(PrivacyViolation):
        Router([cloud, local]).complete(request(PrivacyTier.SENSITIVE), "cloud")
    assert local.requests == []


def test_the_tier_cannot_be_left_out() -> None:
    with pytest.raises(TypeError):
        LLMRequest(prompt="no tier given")  # type: ignore[call-arg]


def test_unknown_and_duplicate_providers_are_errors() -> None:
    router = Router([FakeProvider("a")])
    with pytest.raises(UnknownProvider):
        router.complete(request(PrivacyTier.PUBLIC), "missing")
    with pytest.raises(ValueError, match="named 'a'"):
        Router([FakeProvider("a"), FakeProvider("a")])


def test_fake_provider_replays_scripted_replies_and_records_requests() -> None:
    fake = FakeProvider("f", replies=["one", "two"])
    router = Router([fake])
    texts = [router.complete(request(PrivacyTier.PUBLIC), "f").text for _ in range(3)]
    assert texts == ["one", "two", "two"]
    assert len(fake.requests) == 3


def test_tiers_order_from_public_to_sensitive() -> None:
    assert PrivacyTier.PUBLIC < PrivacyTier.PERSONAL < PrivacyTier.SENSITIVE


class _Flaky(FakeProvider):
    """Fails with the scripted errors first, then answers."""

    def __init__(self, errors: list[ProviderError]) -> None:
        super().__init__("flaky")
        self.errors = errors
        self.calls = 0

    def complete(self, request: LLMRequest) -> LLMResponse:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return super().complete(request)


_ASK = LLMRequest(prompt="hi", tier=PrivacyTier.PUBLIC)


def test_a_rate_limited_call_waits_and_retries_once() -> None:
    waits: list[float] = []
    flaky = _Flaky([ProviderError("x", "HTTP 429 (busy)", 429)])
    router = Router([flaky], sleep=waits.append)
    assert router.complete(_ASK, "flaky").text == "ok"
    assert waits == [RATE_LIMIT_WAIT_SECONDS] and flaky.calls == 2


def test_a_provider_failing_three_calls_in_a_row_is_benched() -> None:
    flaky = _Flaky([ProviderError("x", "request failed (ReadTimeout)")] * 10)
    router = Router([flaky], sleep=lambda _: None)
    for _ in range(BENCH_AFTER):
        with pytest.raises(ProviderError):
            router.complete(_ASK, "flaky")
    assert flaky.calls == BENCH_AFTER
    with pytest.raises(ProviderError, match="benched"):
        router.complete(_ASK, "flaky")
    assert flaky.calls == BENCH_AFTER  # not called again


def test_a_benched_provider_is_tried_again_after_the_bench_ends() -> None:
    now = [0.0]
    flaky = _Flaky([ProviderError("x", "request failed (ReadTimeout)")] * BENCH_AFTER)
    router = Router([flaky], sleep=lambda _: None, clock=lambda: now[0])
    for _ in range(BENCH_AFTER):
        with pytest.raises(ProviderError):
            router.complete(_ASK, "flaky")
    now[0] += BENCH_SECONDS + 1
    assert router.complete(_ASK, "flaky").text == "ok"


def test_a_failed_test_call_benches_the_provider_again_at_once() -> None:
    now = [0.0]
    flaky = _Flaky([ProviderError("x", "request failed (ReadTimeout)")] * (BENCH_AFTER + 1))
    router = Router([flaky], sleep=lambda _: None, clock=lambda: now[0])
    for _ in range(BENCH_AFTER):
        with pytest.raises(ProviderError):
            router.complete(_ASK, "flaky")
    now[0] += BENCH_SECONDS + 1
    with pytest.raises(ProviderError):
        router.complete(_ASK, "flaky")
    with pytest.raises(ProviderError, match="benched"):
        router.complete(_ASK, "flaky")


def test_a_success_resets_the_failure_count() -> None:
    flaky = _Flaky([ProviderError("x", "boom")] * 2)
    router = Router([flaky])
    for _ in range(2):
        with pytest.raises(ProviderError):
            router.complete(_ASK, "flaky")
    router.complete(_ASK, "flaky")
    flaky.errors = [ProviderError("x", "boom")] * 2
    for _ in range(2):
        with pytest.raises(ProviderError):
            router.complete(_ASK, "flaky")
    assert router.complete(_ASK, "flaky").text == "ok"


def test_calls_are_spaced_to_the_per_minute_limit() -> None:
    now = [100.0]
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    router = Router(
        [FakeProvider("free")],
        sleep=sleep,
        clock=lambda: now[0],
        limits={"free": RateLimit(per_minute=6)},
    )
    router.complete(_ASK, "free")
    now[0] += 4  # 4 s passed on their own; 10 s are required between calls
    router.complete(LLMRequest(prompt="again", tier=PrivacyTier.PUBLIC), "free")
    assert waits == [pytest.approx(6.0)]


def test_the_daily_cap_stops_calls_and_says_the_rest_waits() -> None:
    free = FakeProvider("free")
    router = Router([free], sleep=lambda _: None, limits={"free": RateLimit(per_day=2)})
    for n in range(2):
        router.complete(LLMRequest(prompt=f"p{n}", tier=PrivacyTier.PUBLIC), "free")
    with pytest.raises(ProviderError) as caught:
        router.complete(LLMRequest(prompt="p3", tier=PrivacyTier.PUBLIC), "free")
    assert "waits for tomorrow" in caught.value.reason
    assert len(free.requests) == 2


def test_requests_refused_one_by_one_do_not_bench_a_healthy_provider() -> None:
    flaky = _Flaky([ProviderError("x", "HTTP 400", 400)] * BENCH_AFTER)
    router = Router([flaky])
    for _ in range(BENCH_AFTER):
        with pytest.raises(ProviderError):
            router.complete(_ASK, "flaky")
    assert router.complete(_ASK, "flaky").text == "ok"


def test_a_retry_after_429_counts_against_the_daily_cap() -> None:
    flaky = _Flaky([ProviderError("x", "HTTP 429 (busy)", 429)])
    router = Router([flaky], sleep=lambda _: None, limits={"flaky": RateLimit(per_day=2)})
    router.complete(_ASK, "flaky")  # one call, two real requests
    with pytest.raises(ProviderError) as caught:
        router.complete(LLMRequest(prompt="next", tier=PrivacyTier.PUBLIC), "flaky")
    assert "waits for tomorrow" in caught.value.reason


def test_hitting_the_daily_cap_on_the_retry_does_not_bench_the_provider() -> None:
    """CH-222: running out of quota is not a provider failure."""
    now = [0.0]
    flaky = _Flaky([ProviderError("x", "HTTP 429 (busy)", 429)] * 10)
    router = Router(
        [flaky], sleep=lambda _: None, clock=lambda: now[0], limits={"flaky": RateLimit(per_day=1)}
    )
    for _ in range(BENCH_AFTER + 1):
        with pytest.raises(ProviderError) as caught:
            router.complete(_ASK, "flaky")
        assert "daily limit" in caught.value.reason or caught.value.status == 429
    assert router._failures.get("flaky", 0) == 0


def test_an_expired_bench_stays_until_the_test_call_is_actually_made() -> None:
    """CH-222: if the daily cap stops the test call, the provider is not cleared unseen."""
    now = [0.0]
    flaky = _Flaky([ProviderError("x", "request failed (ReadTimeout)")] * 10)
    router = Router(
        [flaky],
        sleep=lambda _: None,
        clock=lambda: now[0],
        limits={"flaky": RateLimit(per_day=BENCH_AFTER)},
    )
    for _ in range(BENCH_AFTER):
        with pytest.raises(ProviderError):
            router.complete(_ASK, "flaky")
    now[0] += BENCH_SECONDS + 1
    with pytest.raises(ProviderError, match="daily limit"):
        router.complete(_ASK, "flaky")
    assert router._failures["flaky"] >= BENCH_AFTER  # still benched, not quietly reset


def test_a_database_error_while_counting_todays_calls_is_retried_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CH-222: a failed seed must not leave the count at 0 for the rest of the run."""

    class _Costs:
        def __init__(self) -> None:
            self.tries = 0

        def calls_today(self, name: str, now: object = None) -> int:
            self.tries += 1
            if self.tries == 1:
                raise RuntimeError("database is locked")
            return 5

        def check_budget(self, provider: object, essential: bool) -> None:
            pass

        def record(self, provider: object, response: object) -> float:
            return 0.0

        def record_failed_attempt(self, provider: object) -> None:
            pass

    costs = _Costs()
    router = Router(
        [FakeProvider("free")],
        costs=costs,  # type: ignore[arg-type]
        limits={"free": RateLimit(per_day=5)},
    )
    router.complete(_ASK, "free")  # the first count failed; the call still goes ahead
    assert "database is locked" in caplog.text
    with pytest.raises(ProviderError, match="daily limit"):
        router.complete(LLMRequest(prompt="again", tier=PrivacyTier.PUBLIC), "free")


def test_a_test_call_that_hits_the_cap_on_its_retry_leaves_the_bench_in_place() -> None:
    """CH-222 review: a 429 on the test call, then the cap, must not lift the bench."""
    now = [0.0]
    errors = [ProviderError("x", "timeout")] * BENCH_AFTER + [ProviderError("x", "429", 429)] * 5
    flaky = _Flaky(errors)
    router = Router(
        [flaky],
        sleep=lambda _: None,
        clock=lambda: now[0],
        limits={"flaky": RateLimit(per_day=BENCH_AFTER + 1)},
    )
    for _ in range(BENCH_AFTER):
        with pytest.raises(ProviderError):
            router.complete(_ASK, "flaky")
    now[0] += BENCH_SECONDS + 1
    with pytest.raises(ProviderError):
        router.complete(_ASK, "flaky")
    assert router._failures["flaky"] >= BENCH_AFTER
