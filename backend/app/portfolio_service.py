"""Shared portfolio calculations and bounded in-process snapshots."""

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from threading import Event, Lock

from .exchange import FIRST_MARKET_DATE, NEW_YORK, market_sessions
from .market import PARTIAL_TTL, MarketDataService, check_refresh_stop
from .observability import note_cache
from .schemas import PortfolioHistory, PortfolioValuation, Transaction
from .transactions import list_transactions
from .valuation import portfolio_history, value_portfolio


@dataclass(frozen=True)
class Snapshot[Value]:
    value: Value
    revision: int
    phase: tuple[date, int]
    expires_at: datetime
    checked_at: datetime


def _phase(now: datetime) -> tuple[date, int]:
    day = now.astimezone(NEW_YORK).date()
    sessions = market_sessions(day, day)
    if not sessions or now < sessions[0].opens:
        return day, 0
    return day, 2 if sessions[0].is_final(now) else 1


class PortfolioService:
    def __init__(self, market: MarketDataService, *, ttl: timedelta = timedelta(minutes=5)):
        self.market = market
        self.ttl = ttl
        self._cache: OrderedDict[tuple, Snapshot] = OrderedDict()
        self._lock = Lock()

    def _cached(self, key: tuple, now: datetime, phase: tuple[date, int]):
        with self._lock:
            candidates = [key]
            if key[0] == "history":
                # A prewarmed annual chart also covers shorter ranges ending on the same date.
                candidates.extend(
                    existing for existing in self._cache
                    if existing[0:2] == key[0:2] and existing[2] < key[2] and existing[3] == key[3]
                )
            for candidate in candidates:
                item = self._cache.get(candidate)
                if not item or not (item.phase == phase and item.revision == self.market.revision
                                    and now < item.expires_at):
                    continue
                self._cache.move_to_end(candidate)
                result = item.value.model_copy(deep=True)
                if key[0] == "history" and candidate != key:
                    result.points = [point for point in result.points if point.date >= key[2]]
                self._note(key[0], result, "hit", item.checked_at, item.expires_at)
                return result
        return None

    @staticmethod
    def _note(kind, value, cache_state, checked, expires):
        valuation = isinstance(value, PortfolioValuation)
        warnings = value.summary.warnings if valuation else value.warnings
        stale = value.summary.is_stale if valuation else bool(warnings)
        note_cache(
            f"portfolio_{kind}", "stale" if stale else cache_state,
            data_at=value.summary.quote_as_of if valuation else None, checked_at=checked, expires_at=expires,
            error_code="incomplete_valuation" if warnings else None,
        )

    def _get[Value: (PortfolioValuation, PortfolioHistory)](
        self, key: tuple, compute: Callable[[], Value],
    ) -> Value:
        now = self.market.clock()
        phase = _phase(now)
        if (cached := self._cached(key, now, phase)) is not None:
            return cached
        # Use the market snapshot lock to coalesce matching concurrent computations.
        # The inner read sees cache entries written while this caller was waiting.
        with self.market.snapshot():
            now = self.market.clock()
            phase = _phase(now)
            if (cached := self._cached(key, now, phase)) is not None:
                return cached
            value = compute()
            check_refresh_stop()
            completed = self.market.clock()
            expires = completed + self.ttl
            if isinstance(value, PortfolioValuation):
                for position in value.positions:
                    if position.is_partial and position.quote_updated_at:
                        expires = min(expires, position.quote_updated_at + PARTIAL_TTL)
                warnings = value.summary.warnings
            else:
                warnings = value.warnings
            if warnings:
                expires = min(expires, completed + timedelta(seconds=30))
            if phase == _phase(completed) and expires > completed:
                with self._lock:
                    self._cache[key] = Snapshot(value.model_copy(deep=True), self.market.revision, phase, expires, completed)
                    self._cache.move_to_end(key)
                    if len(self._cache) > 32:
                        self._cache.popitem(last=False)
            self._note(key[0], value, "refreshed", completed, expires if expires > completed else None)
            return value

    @staticmethod
    def _ledger_key(trades: list[Transaction]) -> tuple:
        return tuple((trade.id, trade.updated_at) for trade in trades)

    def value(self, trades: list[Transaction]) -> PortfolioValuation:
        return self._get(("valuation", self._ledger_key(trades)), lambda: value_portfolio(trades, self.market))

    def history(self, trades: list[Transaction], start: date, end: date) -> PortfolioHistory:
        return self._get(("history", self._ledger_key(trades), start, end),
                         lambda: portfolio_history(trades, self.market, start, end))

    def warm(self, stop: Event) -> None:
        with self.market.background(stop):
            trades = list_transactions(self.market.database)
            if not trades:
                return
            self.value(trades)
            check_refresh_stop()
            today = self.market.today()
            self.history(trades, max(FIRST_MARKET_DATE, today - timedelta(days=365)), today)
