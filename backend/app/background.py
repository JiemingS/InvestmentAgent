"""Application-owned service refresh, independent of the Agent executor."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
import math
import os
from threading import Event
from time import monotonic

from .agent.inference_queue import background_inference
from .market import RefreshStopped
from .observability import BackgroundJobStatus, CacheTrace, trace_cache
from .portfolio_service import PortfolioService
from .research.economic_service import EconomicService

LOGGER = logging.getLogger(__name__)


def _seconds(name: str, default: float) -> float:
    value = float(os.getenv(name, str(default)))
    if not math.isfinite(value) or not 0 < value <= 7 * 86400:
        raise ValueError(f"{name} must be a positive interval of no more than seven days.")
    return value


@dataclass(frozen=True)
class BackgroundSettings:
    enabled: bool
    portfolio_interval: float
    economic_interval: float
    portfolio_ttl: float
    calendar_ttl: float
    readings_ttl: float
    shutdown_grace: float

    @classmethod
    def from_env(cls) -> "BackgroundSettings":
        return cls(
            enabled=os.getenv("INVESTMENT_BACKGROUND_ENABLED", "1").strip().lower() not in {"0", "false", "off", "no"},
            portfolio_interval=_seconds("INVESTMENT_PORTFOLIO_REFRESH_SECONDS", 300),
            economic_interval=_seconds("INVESTMENT_ECONOMIC_REFRESH_SECONDS", 300),
            portfolio_ttl=_seconds("INVESTMENT_PORTFOLIO_CACHE_SECONDS", 300),
            calendar_ttl=_seconds("INVESTMENT_CALENDAR_CACHE_SECONDS", 86400),
            readings_ttl=_seconds("INVESTMENT_ECONOMIC_READINGS_CACHE_SECONDS", 3600),
            shutdown_grace=_seconds("INVESTMENT_BACKGROUND_SHUTDOWN_SECONDS", 15),
        )


class BackgroundScheduler:
    def __init__(self, portfolio: PortfolioService, economic: EconomicService, settings: BackgroundSettings):
        self.portfolio = portfolio
        self.economic = economic
        self.settings = settings
        self._stop = asyncio.Event()
        self._stop_thread = Event()
        self._tasks: list[asyncio.Task] = []
        self._status = {
            name: BackgroundJobStatus(id=name, status="idle" if settings.enabled else "skipped")
            for name in ("portfolio", "economic")
        }
        self._active: dict[str, tuple[float, CacheTrace]] = {}

    def snapshot(self) -> list[BackgroundJobStatus]:
        results = []
        for name, status in self._status.items():
            current = self._active.get(name)
            if current:
                started, cache = current
                status = status.model_copy(update={
                    "elapsed_ms": round((monotonic() - started) * 1000), "cache": cache.snapshot(),
                })
            results.append(status)
        return results

    def start(self) -> None:
        if not self.settings.enabled or self._tasks or self._stop.is_set():
            return
        for name, status in self._status.items():
            self._status[name] = status.model_copy(update={"status": "queued"})
        self._tasks = [
            asyncio.create_task(self._run("portfolio", self.settings.portfolio_interval, self._warm_portfolio),
                                name="background-portfolio"),
            asyncio.create_task(self._run("economic", self.settings.economic_interval, self._warm_economic),
                                name="background-economic"),
        ]

    async def _warm_portfolio(self) -> None:
        await asyncio.to_thread(self.portfolio.warm, self._stop_thread)

    async def _warm_economic(self) -> None:
        await self.economic.warm(self._stop)

    async def _run(self, name: str, interval: float, operation: Callable[[], Awaitable[None]]) -> None:
        while not self._stop.is_set():
            cache = CacheTrace()
            tick = monotonic()
            previous = self._status[name]
            self._active[name] = (tick, cache)
            self._status[name] = previous.model_copy(update={
                "status": "retrying" if previous.last_outcome in {"failed", "partial"} else "running",
                "started_at": datetime.now(UTC), "next_run_at": None,
            })
            error_code = None
            outcome = "completed"
            try:
                with trace_cache(cache), background_inference():
                    await operation()
            except (RefreshStopped, asyncio.CancelledError):
                outcome = "interrupted"
            except Exception as error:
                outcome = "failed"
                error_code = "refresh_failed"
                LOGGER.warning("Background %s refresh failed (%s).", name, type(error).__name__)
            finally:
                observations = cache.snapshot()
                if outcome == "completed" and any(item.error_code for item in observations):
                    outcome = "partial"
                    error_code = "partial_refresh"
                now = datetime.now(UTC)
                stopped = self._stop.is_set() or outcome == "interrupted"
                self._status[name] = self._status[name].model_copy(update={
                    "status": ("interrupted" if outcome == "interrupted" else "failed" if outcome == "failed"
                               else "completed" if stopped else "waiting"),
                    "last_outcome": outcome, "error_code": error_code,
                    "finished_at": now, "elapsed_ms": round((monotonic() - tick) * 1000),
                    "next_run_at": None if stopped else now + timedelta(seconds=interval), "cache": observations,
                })
                self._active.pop(name, None)
            if stopped:
                return
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except TimeoutError:
                pass

    async def close(self) -> None:
        self._stop_thread.set()
        self._stop.set()
        if self._tasks:
            _, running = await asyncio.wait(self._tasks, timeout=self.settings.shutdown_grace)
            for task in running:
                LOGGER.warning("%s exceeded the graceful shutdown interval.", task.get_name())
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks.clear()
            for name, status in self._status.items():
                if status.status in {"queued", "waiting", "failed"}:
                    self._status[name] = status.model_copy(update={"status": "interrupted", "next_run_at": None})
        await self.economic.close()
