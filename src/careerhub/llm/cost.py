"""The cost log and the monthly budget.

Every call that reaches a provider is logged with its tokens and an estimated price. Cache hits
cost nothing and are not logged. Local models are free. When this month's cloud spend reaches the
budget, the router refuses calls that aren't marked `essential` (raises `BudgetExceeded`);
a model priced at $0 goes on.
Prices are estimates from a table the caller supplies; they change, so they aren't hard-coded.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from careerhub.core.models import LLMUsage, RunLog, utcnow
from careerhub.llm.provider import Destination, Provider
from careerhub.llm.types import LLMResponse

#: Essential calls may spend up to this multiple of the monthly budget before they pause too.
ESSENTIAL_CEILING = 2.0


class BudgetExceeded(Exception):
    """The month's model spending has reached the budget and the call isn't essential."""

    #: True when a free model on the same route had also reached its daily limit.
    limit_reached_too = False


@dataclass(frozen=True)
class Price:
    """Dollars per million tokens for one model."""

    input_per_mtok: float
    output_per_mtok: float


def month_start(now: datetime) -> datetime:
    """Return midnight UTC on the first day of `now`'s month."""
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


#: Provider daily quotas (Google's, notably) reset at midnight Pacific time.
QUOTA_ZONE = ZoneInfo("America/Los_Angeles")


def quota_day_start(now: datetime) -> datetime:
    """Return when the quota day containing `now` began: midnight Pacific, as a UTC time."""
    local = now.astimezone(QUOTA_ZONE)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(UTC)


class CostLog:
    """Records usage and answers "how much this month?"."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        monthly_budget_usd: float,
        prices: Mapping[str, Price] | None = None,
        run_id: int | None = None,
    ) -> None:
        """Create a log.

        `prices` maps a provider name to its `Price`; a cloud provider with none logs $0 (and
        should be fixed). `run_id` ties the calls to a `run_log` row.
        """
        self._sessions = sessions
        self.monthly_budget_usd = monthly_budget_usd
        self._prices = dict(prices or {})
        self._run_id = run_id

    def estimate(self, provider: Provider, response: LLMResponse) -> float:
        """Estimated dollars for `response`: zero for local models or an unpriced provider."""
        price = self._prices.get(provider.name)
        if provider.destination is Destination.LOCAL or price is None:
            return 0.0
        return (
            response.input_tokens * price.input_per_mtok
            + response.output_tokens * price.output_per_mtok
        ) / 1_000_000

    def record(self, provider: Provider, response: LLMResponse) -> float:
        """Log one call and return its estimated cost. Also adds it to the run's `cost_usd`."""
        cost = self.estimate(provider, response)
        with self._sessions() as session:
            session.add(
                LLMUsage(
                    run_id=self._run_id,
                    provider=provider.name,
                    model=provider.model,
                    input_tokens=response.input_tokens,
                    output_tokens=response.output_tokens,
                    cost_usd=cost,
                )
            )
            run = session.get(RunLog, self._run_id) if self._run_id is not None else None
            if run is not None:
                run.cost_usd += cost
            session.commit()
        return cost

    def record_failed_attempt(self, provider: Provider) -> None:
        """Log a request that failed (429, timeout, server error) as a zero-cost call.

        The provider still counted it against its daily quota, so `calls_today` must too. It
        needs no new column: a row with no tokens and no cost is a failed attempt.
        """
        with self._sessions() as session:
            session.add(
                LLMUsage(
                    run_id=self._run_id,
                    provider=provider.name,
                    model=provider.model,
                    input_tokens=0,
                    output_tokens=0,
                    cost_usd=0.0,
                )
            )
            session.commit()

    def spent_this_month(self, now: datetime | None = None) -> float:
        """Total estimated dollars logged since the start of the current UTC month."""
        start = month_start(now or utcnow())
        with self._sessions() as session:
            total = session.scalar(
                select(func.coalesce(func.sum(LLMUsage.cost_usd), 0.0)).where(
                    LLMUsage.created_at >= start
                )
            )
        return float(total or 0.0)

    def calls_today(self, provider_name: str, now: datetime | None = None) -> int:
        """Count the calls logged for `provider_name` since the quota day began."""
        start = quota_day_start(now or utcnow())
        with self._sessions() as session:
            total = session.scalar(
                select(func.count())
                .select_from(LLMUsage)
                .where(LLMUsage.provider == provider_name, LLMUsage.created_at >= start)
            )
        return int(total or 0)

    def check_budget(self, provider: Provider, essential: bool) -> None:
        """Raise `BudgetExceeded` if a cloud call would run past the budget.

        Non-essential calls stop at the budget. Essential calls get some headroom, but stop at
        `ESSENTIAL_CEILING` times the budget, so spending always has an upper limit. A model that
        costs nothing (local, or a free one with prices of 0) is never stopped: refusing it saves
        nothing. One with no price is stopped, because what it costs is unknown.
        """
        price = self._prices.get(provider.name)
        free = price is not None and price.input_per_mtok == 0 and price.output_per_mtok == 0
        if free or provider.destination is Destination.LOCAL:
            return
        limit = self.monthly_budget_usd * (ESSENTIAL_CEILING if essential else 1.0)
        if self.spent_this_month() >= limit:
            kind = "even essential calls are" if essential else "calls that aren't essential are"
            raise BudgetExceeded(
                f"The monthly model budget (${self.monthly_budget_usd:.2f}) is reached; "
                f"{provider.name!r}: {kind} paused."
            )
