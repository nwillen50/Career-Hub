"""The router: the single choke point where every model call is checked.

`Router.complete` refuses a call before it reaches a provider if the provider isn't allowed to
see the call's privacy tier (PRD, "Privacy tiers"):

| Tier      | Local provider | Cloud provider                                    |
| --------- | -------------- | ------------------------------------------------- |
| PUBLIC    | allowed        | allowed                                           |
| PERSONAL  | allowed        | allowed unless the provider trains on API data    |
| SENSITIVE | allowed        | refused                                           |

There is no fallback: a refused call raises `PrivacyViolation` and never tries another provider
on its own, so a privacy rule can't be bypassed by "retry elsewhere".

Two things keep a big run from hammering a provider that can't answer (CH-216): a rate-limited
call (HTTP 429), or one that failed on the provider's side (HTTP 500 and up), waits and is retried
once, and a provider that fails `BENCH_AFTER` calls in a
row is benched for `BENCH_SECONDS`, then tried once more, so 1,500 postings don't each
wait out a timeout before falling back to the next model.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from careerhub.core.models import utcnow
from careerhub.llm.cache import ResponseCache
from careerhub.llm.cost import CostLog, quota_day_start
from careerhub.llm.provider import Destination, Provider
from careerhub.llm.providers import ProviderError, UnusableReply
from careerhub.llm.types import LLMRequest, LLMResponse, PrivacyTier

#: Consecutive failures after which a provider is skipped for a while.
BENCH_AFTER = 3
#: Refusals in a row, with no answer in between, after which the provider is skipped too: that many
#: postings can't all be at fault (out of credit is also an HTTP 400) (CH-227).
BENCH_AFTER_REFUSALS = 10
#: How long a benched provider is skipped before one call is allowed to test it again.
BENCH_SECONDS = 600.0
#: Seconds to wait before retrying a call the provider rate limited (HTTP 429).
RATE_LIMIT_WAIT_SECONDS = 20.0
#: Seconds to wait before retrying a call that failed on the provider's side (HTTP 500 and up).
SERVER_WAIT_SECONDS = 10.0
#: How often one run may wait for a bench to end when no other model can answer.
MAX_BENCH_WAITS = 3


class DailyLimitReached(ProviderError):
    """The provider's daily request cap is used up; not a sign the model is unhealthy."""


class Benched(ProviderError):
    """The provider is skipped for now. `seconds` says for how long.

    `passing` is false when waiting won't help: a rejected key, or no credit.
    """

    def __init__(self, name: str, seconds: float, passing: bool) -> None:
        """Keep how long the bench still lasts, and whether it is worth waiting for."""
        super().__init__(f"{name}: benched", "skipped for a while after repeated failures in a row")
        self.seconds = seconds
        self.passing = passing


@dataclass(frozen=True)
class RateLimit:
    """A provider's request limits (a free tier allows only a few a minute and a day)."""

    per_minute: int | None = None
    per_day: int | None = None


#: HTTP statuses that usually blame the one request, not the provider, so a few never bench it.
#: 404 isn't here: it means the model id is wrong, which no other posting will fix.
_REQUEST_SPECIFIC = frozenset({400, 413, 422})


#: A rejected key, and a model id that doesn't exist. A 403 can be about one text (some services
#: answer so to a flagged one), so it counts only once two different requests got it.
_USER_MUST_ACT = frozenset({401, 404})


def blames_request(error: ProviderError) -> bool:
    """Say whether `error` is probably about this one request (too long, blocked, no text)."""
    if error.out_of_credit:  # Anthropic says so with a 400
        return False
    return isinstance(error, UnusableReply) or error.status in _REQUEST_SPECIFIC


class PrivacyViolation(Exception):
    """The call's data is too sensitive for the chosen provider."""


class UnknownProvider(KeyError):
    """No provider with that name is registered."""


def check_allowed(tier: PrivacyTier, provider: Provider) -> None:
    """Raise `PrivacyViolation` unless `provider` may see data of this `tier`."""
    if provider.destination is Destination.LOCAL:
        return
    if tier >= PrivacyTier.SENSITIVE:
        raise PrivacyViolation(
            f"{tier.name} data stays on this Mac; {provider.name!r} is a cloud provider."
        )
    if tier >= PrivacyTier.PERSONAL and provider.trains_on_data:
        raise PrivacyViolation(
            f"{provider.name!r} may train on API data, so it can't see {tier.name} data. "
            'For a model of your own that does not train on your data, set "trains_on_data": false '
            "for it in settings.json."
        )


def _day_used_up(name: str) -> DailyLimitReached:
    """Return the error for a provider that itself said its quota for today is gone (CH-328)."""
    return DailyLimitReached(
        f"{name}: daily limit",
        "the provider says today's requests are used up; the rest waits for tomorrow",
    )


class Router:
    """Sends requests to named providers, after the privacy check."""

    def __init__(
        self,
        providers: Iterable[Provider],
        cache: ResponseCache | None = None,
        costs: CostLog | None = None,
        sleep: Callable[[float], None] = time.sleep,
        limits: dict[str, RateLimit] | None = None,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        """Register providers by name (duplicates are an error).

        A `cache` answers repeated calls; a `costs` log records spending and enforces the budget.
        `clock` measures waits; `now` is the date and time, which says when a daily quota resets.
        """
        self._cache = cache
        self._costs = costs
        self._sleep = sleep
        self._clock = clock
        self._now = now
        self._limits = limits or {}
        self._sent: dict[str, int] = {}
        self._last_sent: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._refusals: dict[str, int] = {}
        self._benched_at: dict[str, float] = {}
        self._bench_passes: dict[str, bool] = {}
        self._bench_waits = 0
        #: Only the nightly run may wait minutes for a model; a person at a page or a terminal is
        #: told at once (CH-318).
        self.patient = False
        #: The quota day on which a provider said that its daily quota is gone.
        self._used_up: dict[str, datetime] = {}
        self._quota_day: dict[str, datetime] = {}
        #: Providers skipped because they were down, rate limited, or over budget ("name: Type").
        self.skipped: list[str] = []
        #: Providers that turned the user away: a rejected key, an empty account, a model that isn't
        #: there. Only the user can put that right (CH-353). One that answers again is taken out.
        self.turned_away: set[str] = set()
        self._forbidden: dict[str, set[int]] = {}  # the requests that got a 403, by provider
        self._providers: dict[str, Provider] = {}
        for provider in providers:
            if provider.name in self._providers:
                raise ValueError(f"Two providers are named {provider.name!r}.")
            self._providers[provider.name] = provider

    def models(self, routes: Sequence[str]) -> list[str]:
        """Return "name:model" for each route: a setting can change the model behind a name."""
        known = self._providers
        return [f"{name}:{known[name].model}" if name in known else name for name in routes]

    def provider(self, name: str) -> Provider:
        """Return the provider registered as `name`."""
        try:
            return self._providers[name]
        except KeyError:
            raise UnknownProvider(name) from None

    def complete(
        self,
        request: LLMRequest,
        provider: str,
        accept: Callable[[LLMResponse], bool] | None = None,
    ) -> LLMResponse:
        """Check privacy, then answer from the cache or send `request` to the provider.

        The privacy check always runs first, so a cached answer is never served to a provider
        that the request's tier forbids. The budget check comes after the cache, because a hit
        is free. Raises `BudgetExceeded` for a non-essential cloud call over budget.

        `accept` lets a caller say whether an answer is usable (for example, valid JSON). Only
        accepted answers are saved in the cache, and a cached answer that isn't accepted is
        ignored and replaced, so one bad answer can't be replayed on every later run.
        """
        chosen = self.provider(provider)
        check_allowed(request.tier, chosen)
        if self._cache is not None:
            hit = self._cache.get(chosen, request)
            if hit is not None and (accept is None or accept(hit)):
                return hit
        if self._costs is not None:
            self._costs.check_budget(chosen, request.essential)
        response = self._call(chosen, request)
        if self._costs is not None:
            self._costs.record(chosen, response)
        if self._cache is not None and (accept is None or accept(response)):
            self._cache.put(chosen, request, response)
        return response

    def _call(self, provider: Provider, request: LLMRequest) -> LLMResponse:
        """Call `provider`, retrying once after a 429 and benching it after repeated failures."""
        name = provider.name
        if self._used_up.get(name) == quota_day_start(self._now()):
            raise _day_used_up(name)
        before = self._failures.get(name, 0)
        probing = before >= BENCH_AFTER
        if probing and (left := BENCH_SECONDS - (self._clock() - self._benched_at[name])) > 0:
            raise Benched(name, left, self._bench_passes.get(name, False))
        # Pace before touching the failure count: if the daily cap stops us here, an expired
        # bench stays in place instead of being lifted without a test call (CH-222).
        self._pace(name)
        if probing:
            self._failures[name] = BENCH_AFTER - 1  # try once; one more failure benches it again
        try:
            try:
                response = self._send(provider, request)
            except ProviderError as error:
                busy = error.status == 429
                if (
                    error.out_of_credit
                    or error.day_used_up
                    or (not busy and (error.status is None or error.status < 500))
                ):
                    raise
                self._sleep(RATE_LIMIT_WAIT_SECONDS if busy else SERVER_WAIT_SECONDS)
                self._pace(name)  # the retry is a real request: count it against the limits
                response = self._send(provider, request)
        except DailyLimitReached:
            if probing:
                self._failures[name] = before  # the test call never finished; keep the bench
            raise  # running out of quota says nothing about whether the model is healthy
        except ProviderError as error:
            if error.day_used_up:
                if probing:
                    self._failures[name] = before
                self._used_up[name] = quota_day_start(self._now())
                raise _day_used_up(name) from None
            if blames_request(error):
                self._refusals[name] = self._refusals.get(name, 0) + 1
                if self._refusals[name] >= BENCH_AFTER_REFUSALS:
                    self._bench(name, self._refusals[name], passing=False)
                raise  # otherwise only this posting was refused; the model itself is fine
            self._failures[name] = self._failures.get(name, 0) + 1
            if self._failures[name] == BENCH_AFTER:
                passing = error.status is None or error.status == 429 or error.status >= 500
                self._bench(name, BENCH_AFTER, passing and not error.out_of_credit)
            raise
        self._failures[name] = self._refusals[name] = 0
        return response

    def wait_for_bench(self, benched: Sequence[Benched]) -> bool:
        """Wait until the first of these providers may be tried again; False if that won't help.

        For when no other model can answer. Without it, a short outage ended the whole night: every
        other posting failed within seconds, while the bench lasted (CH-318). A run waits at most
        `MAX_BENCH_WAITS` times, so a provider that stays down can't hold it.
        """
        waits = [error.seconds for error in benched if error.passing]
        if not self.patient or not waits or self._bench_waits >= MAX_BENCH_WAITS:
            return False
        self._bench_waits += 1
        logging.getLogger("careerhub.llm").warning(
            "no model can answer now; waiting %d seconds", int(min(waits))
        )
        self._sleep(min(waits) + 1)
        return True

    def _bench(self, name: str, failures: int, passing: bool) -> None:
        """Skip `name` for `BENCH_SECONDS`, after `failures` failed calls in a row."""
        self._bench_passes[name] = passing
        self._failures[name] = BENCH_AFTER
        self._benched_at[name] = self._clock()
        logging.getLogger("careerhub.llm").warning(
            "model %s failed %d times in a row; skipped for %d seconds",
            name,
            failures,
            int(BENCH_SECONDS),
        )

    def _send(self, provider: Provider, request: LLMRequest) -> LLMResponse:
        """Send one real request; a failure is logged, because it still used quota."""
        try:
            response = provider.complete(request)
            self._welcomed(provider.name)
            return response
        except ProviderError as error:
            if isinstance(error, UnusableReply):  # it did answer
                self._welcomed(provider.name)
            if error.status == 403:
                self._forbidden.setdefault(provider.name, set()).add(hash(request.prompt))
            forbidden = len(self._forbidden.get(provider.name, ())) > 1
            if error.out_of_credit or error.status in _USER_MUST_ACT or forbidden:
                self.turned_away.add(provider.name)
            if self._costs is not None:
                try:
                    if isinstance(error, UnusableReply):  # no answer, but its tokens were billed
                        used = (error.input_tokens, error.output_tokens)
                        self._costs.record(
                            provider, LLMResponse("", provider.name, provider.model, *used)
                        )
                    else:
                        self._costs.record_failed_attempt(provider)
                except Exception:  # never let bookkeeping hide the real error
                    logging.getLogger("careerhub.llm").warning(
                        "could not log a failed request to %s", provider.name, exc_info=True
                    )
            raise

    def _welcomed(self, name: str) -> None:
        """Note that a provider answered, so the key, the account and the model are fine."""
        self.turned_away.discard(name)
        self._forbidden.pop(name, None)

    def _pace(self, name: str) -> None:
        """Keep to the provider's limits: space calls out, and stop at the daily cap.

        The calls logged today count, also those of an earlier run or of another one at work now
        (CH-328), so a second run the same day does not spend the quota again. A run that passes
        midnight Pacific, when the quota resets, starts counting the new day (CH-227).
        """
        limit = self._limits.get(name)
        if limit is None:
            return
        now = self._now()
        today = quota_day_start(now)
        if self._quota_day.setdefault(name, today) != today:
            self._quota_day[name] = today
            self._sent[name] = 0
        if self._costs is not None and limit.per_day is not None:
            try:
                logged = self._costs.calls_today(name, now)
                self._sent[name] = max(self._sent.get(name, 0), logged)
            except Exception:  # a locked database must not stop the run, but must be seen
                logging.getLogger("careerhub.llm").warning(
                    "could not read today's request count for %s; will try again",
                    name,
                    exc_info=True,
                )
        if limit.per_day is not None and self._sent.get(name, 0) >= limit.per_day:
            raise DailyLimitReached(
                f"{name}: daily limit",
                f"daily limit of {limit.per_day} requests reached; the rest waits for tomorrow",
            )
        if limit.per_minute is not None and name in self._last_sent:
            wait = 60.0 / limit.per_minute - (self._clock() - self._last_sent[name])
            if wait > 0:
                self._sleep(wait)
        self._last_sent[name] = self._clock()
        self._sent[name] = self._sent.get(name, 0) + 1
