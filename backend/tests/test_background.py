import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from threading import Event, current_thread

import pytest
from fastapi.testclient import TestClient

from app.background import BackgroundScheduler, BackgroundSettings
from app.db import connect, migrate
from app.main import create_app
from app.market import MarketDataService, RefreshStopped
from app.portfolio_service import PortfolioService
from app.research.calendar_service import CalendarService
from app.research.calendars import CalendarBatch
from app.research.economic_readings import EconomicReading
from app.research.economic_service import EconomicService
from app.research.models import Agency, Event as CalendarEvent
from app.research.polymarket import Polymarket
from app.research.store import migrate_research
from app.schemas import TransactionInput
from app.transactions import create_transaction, list_transactions, update_transaction
from test_market import Provider, day, utc
from test_portfolio import trade


def _cpi(day_value: str, *, id="cpi", sequence=None) -> CalendarEvent:
    return CalendarEvent(
        id=id, agency=Agency.BLS, event_type="CPI", title="Consumer Price Index",
        event_date=day_value, end_date=day_value, timezone="America/New_York",
        scheduled_at_utc=f"{day_value}T13:30:00Z", last_verified_at=f"{day_value}T13:30:00Z",
        source_url="https://www.bls.gov/schedule/", sequence=sequence,
    )


def _readings(now):
    return [EconomicReading(label="CPI", unit="index", period="2023-12", actual=Decimal("312.2"),
                            previous=Decimal("310.4"), previous_period="2023-11",
                            source="https://data.bls.gov/timeseries/CUSR0000SA0", checked_at=now)]


def test_app_starts_with_both_jobs_in_flight_and_no_news_job(tmp_path, monkeypatch):
    monkeypatch.setenv("INVESTMENT_BACKGROUND_ENABLED", "1")
    database = tmp_path / "portfolio.sqlite3"
    migrate(database)
    create_transaction(database, TransactionInput(**trade()))
    portfolio_started, portfolio_release = Event(), Event()
    economic_started, economic_finished = Event(), Event()
    release_calendar = asyncio.Event()

    class BlockedQuotes(Provider):
        def fetch(self, symbol, start, end):
            portfolio_started.set()
            assert portfolio_release.wait(4), "Startup or foreground reads blocked on Yahoo."
            return super().fetch(symbol, start, end)

    app = create_app(database, BlockedQuotes())
    now = utc("2024-01-06T18:00:00Z")
    app.state.market.clock = lambda: now
    app.state.economic_calendar.clock = lambda: now

    async def load(agency, checked):
        economic_started.set()
        await asyncio.wait_for(release_calendar.wait(), 4)
        return CalendarBatch([_cpi("2024-01-11")])

    async def warm_markets(events, today):
        economic_finished.set()

    async def task_names():
        return {task.get_name() for task in asyncio.all_tasks() if task.get_name().startswith("background-")}

    monkeypatch.setattr(app.state.economic_calendar.provider, "load", load)
    monkeypatch.setattr(app.state.polymarket, "for_events", warm_markets)
    with TestClient(app) as client:
        try:
            assert portfolio_started.wait(2) and economic_started.wait(2)
            response = client.get("/api/agent/status")
            status = response.json()
            assert status["version"] == 1 and status["executor"] == "langgraph"
            assert [(job["id"], job["origin"], job["status"]) for job in status["background"]] == [
                ("portfolio", "background", "running"), ("economic", "background", "running"),
            ]
            assert client.get("/api/transactions").json()[0]["symbol"] == "VOO"
            assert client.portal.call(task_names) == {"background-portfolio", "background-economic"}
        finally:
            portfolio_release.set()
            client.portal.call(release_calendar.set)
        assert economic_finished.wait(2)
        assert client.get("/api/portfolio/valuation").json()["summary"]["market_value"] == "100"

        async def completed_snapshot():
            async with asyncio.timeout(2):
                while True:
                    jobs = app.state.background_scheduler.snapshot()
                    if all(job.next_run_at is not None for job in jobs):
                        return jobs
                    await asyncio.sleep(0.01)

        portfolio, economy = client.portal.call(completed_snapshot)
        assert portfolio.last_outcome == economy.last_outcome == "completed"
        assert portfolio.elapsed_ms >= 0 and economy.next_run_at > economy.finished_at
        assert any(item.resource == "portfolio_history" and item.expires_at for item in portfolio.cache)
        assert any(item.resource == "calendar_bls" and item.data_at for item in economy.cache)


def test_market_force_joins_overlapping_background_fetch_but_later_force_still_refreshes(tmp_path, monkeypatch):
    database = tmp_path / "portfolio.sqlite3"
    migrate(database)
    started, released, admitted = Event(), Event(), Event()

    class BlockedQuotes(Provider):
        def fetch(self, symbol, start, end):
            started.set()
            assert released.wait(3)
            return super().fetch(symbol, start, end)

    provider = BlockedQuotes()
    market = MarketDataService(database, provider, lambda: utc("2024-01-06T18:00:00Z"))
    snapshot = market.snapshot

    @contextmanager
    def observe():
        if current_thread().name.startswith("foreground"):
            admitted.set()
        with snapshot():
            yield

    monkeypatch.setattr(market, "snapshot", observe)
    start, end = date(2024, 1, 2), date(2024, 1, 5)
    with ThreadPoolExecutor(1, thread_name_prefix="background") as bg, ThreadPoolExecutor(
        1, thread_name_prefix="foreground",
    ) as fg:
        background = bg.submit(market.get_market_history, "VOO", start, end)
        assert started.wait(2)
        foreground = fg.submit(market.get_market_history, "VOO", start, end, force=True)
        try:
            assert admitted.wait(2)
        finally:
            released.set()
        assert foreground.result(2) == background.result(2)
    assert provider.calls == [("VOO", start, end)]
    market.get_market_history("VOO", start, end, force=True)
    assert provider.calls == [("VOO", start, end), ("VOO", start, end)]


def test_portfolio_shares_warm_snapshots_and_invalidates_on_ledger_prices_and_ttl(tmp_path, monkeypatch):
    from app import portfolio_service as implementation

    database = tmp_path / "portfolio.sqlite3"
    migrate(database)
    provider = Provider()
    clock = [utc("2024-01-06T18:00:00Z")]
    market = MarketDataService(database, provider, lambda: clock[0])
    service = PortfolioService(market, ttl=timedelta(minutes=2))
    original = create_transaction(database, TransactionInput(**trade()))
    trades = list_transactions(database)
    values, charts = [], []
    compute_value, compute_chart = implementation.value_portfolio, implementation.portfolio_history

    def value(*args):
        values.append(1)
        return compute_value(*args)

    def chart(*args):
        charts.append(1)
        return compute_chart(*args)

    monkeypatch.setattr(implementation, "value_portfolio", value)
    monkeypatch.setattr(implementation, "portfolio_history", chart)
    service.warm(Event())
    assert service.value(trades).summary.market_value == 100
    assert [point.market_value for point in service.history(trades, day("2024-01-03"), day("2024-01-06")).points] == [100] * 3
    assert len(values) == len(charts) == len(provider.calls) == 1

    provider.closes[("VOO", day("2024-01-05"))] = "62"
    market.get_market_history("VOO", day("2024-01-05"), day("2024-01-05"), force=True)
    assert service.value(trades).summary.market_value == 124
    update_transaction(database, original.id, TransactionInput(**trade(quantity="3")))
    trades = list_transactions(database)
    assert service.value(trades).summary.market_value == 186

    clock[0] += timedelta(minutes=2)
    assert service.value(trades).summary.market_value == 186
    assert len(values) == 4 and len(provider.calls) == 2

    clock[0] = utc("2024-01-08T23:00:00Z")
    service.warm(Event())
    assert provider.calls[-1] == ("VOO", day("2024-01-04"), day("2024-01-08"))
    assert len(provider.calls) == 3


def test_stopping_background_discards_a_quote_batch_that_has_not_been_committed(tmp_path):
    database = tmp_path / "portfolio.sqlite3"
    migrate(database)
    create_transaction(database, TransactionInput(**trade()))
    entered, released, stop = Event(), Event(), Event()

    class BlockedQuotes(Provider):
        def fetch(self, symbol, start, end):
            entered.set()
            assert released.wait(3)
            return super().fetch(symbol, start, end)

    service = PortfolioService(MarketDataService(database, BlockedQuotes(),
                                                 lambda: utc("2024-01-06T18:00:00Z")))
    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(service.warm, stop)
        try:
            assert entered.wait(2)
        finally:
            stop.set()
            released.set()
        with pytest.raises(RefreshStopped):
            future.result(2)
    with connect(database) as db:
        assert db.execute("SELECT count(*) FROM market_prices").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM market_sync_state").fetchone()[0] == 0


def test_calendar_joins_force_refresh_and_survives_waiter_cancellation(tmp_path):
    path = tmp_path / "research.sqlite3"
    migrate_research(path)
    calls = []

    async def scenario():
        entered, released = asyncio.Event(), asyncio.Event()

        class Feed:
            async def load(self, agency, checked):
                calls.append(agency)
                entered.set()
                await released.wait()
                return CalendarBatch([_cpi("2024-01-11")])

        calendar = CalendarService(path, Feed(), lambda: utc("2024-01-06T18:00:00Z"))
        background = asyncio.create_task(calendar.refresh([Agency.BLS]))
        await entered.wait()
        front = asyncio.create_task(calendar.refresh([Agency.BLS], force=True))
        background.cancel()
        try:
            await background
        except asyncio.CancelledError:
            pass
        released.set()
        [status] = await front
        assert status.status == "ok"
        assert calls == [Agency.BLS]
        await calendar.refresh([Agency.BLS])
        assert calls == [Agency.BLS]
        await calendar.refresh([Agency.BLS], force=True)
        assert calls == [Agency.BLS, Agency.BLS]
        await calendar.close()

    asyncio.run(scenario())


def test_economic_warming_shares_reading_and_prediction_ttls_and_caches_last_good(tmp_path, monkeypatch):
    path = tmp_path / "research.sqlite3"
    migrate_research(path)
    now = [utc("2024-01-11T18:00:00Z")]
    observed = []
    queried = []
    events = [_cpi("2024-01-11"), _cpi("2024-02-13", id="next")]
    failure = False

    async def official(topic, today):
        observed.append((topic, today))
        return [] if failure else _readings(now[0])

    async def run():
        class Feed:
            async def load(self, agency, checked):
                if agency != Agency.BLS:
                    raise ValueError("No fixture events for this agency.")
                return CalendarBatch(events)

        calendar = CalendarService(path, Feed(), lambda: now[0])
        prediction = Polymarket()

        async def search(client, query, *, active_only):
            queried.append(query)
            return now[0], []

        monkeypatch.setattr(prediction, "_search", search)
        service = EconomicService(calendar, prediction, readings=official, ttl=timedelta(minutes=1))
        await service.warm(asyncio.Event())
        first = await service.reading("CPI", events)
        assert len(first.readings) == 1 and len(observed) == 1
        await prediction.for_events([events[1]], now[0].date())
        assert len(queried) == 1
        revised = [events[0].model_copy(update={"sequence": 2}), events[1]]
        await service.reading("CPI", revised)
        assert len(observed) == 2

        nonlocal failure
        failure = True
        now[0] += timedelta(minutes=1)
        stale = await service.reading("CPI", revised)
        assert stale.stale and stale.readings == first.readings and len(observed) == 3
        assert await service.reading("CPI", revised) == stale and len(observed) == 3
        await service.close()

    asyncio.run(run())


def test_scheduler_drains_thread_and_cancels_owned_economic_io(tmp_path):
    portfolio_started, portfolio_stopped = Event(), Event()

    class Portfolio:
        def warm(self, stop):
            portfolio_started.set()
            assert stop.wait(2)
            portfolio_stopped.set()

    async def run():
        entered, cancelled = asyncio.Event(), asyncio.Event()

        class BlockingFeed:
            async def load(self, agency, checked):
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

        path = tmp_path / "research.sqlite3"
        migrate_research(path)
        service = EconomicService(CalendarService(path, BlockingFeed()), Polymarket())
        settings = BackgroundSettings(True, 60, 60, 30, 60, 60, 0.2)
        scheduler = BackgroundScheduler(Portfolio(), service, settings)
        scheduler.start()
        await asyncio.wait_for(entered.wait(), 2)
        assert await asyncio.to_thread(portfolio_started.wait, 2)
        await scheduler.close()
        assert portfolio_stopped.is_set() and cancelled.is_set()
        assert not any(task.get_name().startswith("background-") for task in asyncio.all_tasks())

    asyncio.run(run())


def test_background_failure_reports_next_check_and_retry_without_raw_error():
    class Portfolio:
        def warm(self, stop):
            pass

    async def run():
        retrying, release = asyncio.Event(), asyncio.Event()
        attempts = 0

        class Economic:
            async def warm(self, stop):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("arbitrary upstream error payload")
                retrying.set()
                await release.wait()

            async def close(self):
                pass

        scheduler = BackgroundScheduler(
            Portfolio(), Economic(), BackgroundSettings(True, 60, 0.3, 30, 60, 60, 0.2),
        )
        scheduler.start()
        try:
            async with asyncio.timeout(2):
                while (failed := scheduler.snapshot()[1]).status != "failed":
                    await asyncio.sleep(0.005)
                assert failed.error_code == "refresh_failed" and failed.next_run_at > failed.finished_at
                assert "arbitrary upstream error payload" not in failed.model_dump_json()
                await retrying.wait()
                retry = scheduler.snapshot()[1]
                assert retry.status == "retrying" and retry.last_outcome == "failed" and retry.origin == "background"
        finally:
            release.set()
            await scheduler.close()

    asyncio.run(run())
