import os
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse

from . import transactions
from .background import BackgroundScheduler, BackgroundSettings
from .agent.ollama import Ollama
from .agent.conversations import ConversationStore
from .agent.routes import router as agent_router
from .db import migrate
from .exchange import FIRST_MARKET_DATE
from .market import MarketDataService, MarketProvider
from .market_models import MarketHistory
from .portfolio import OversellError
from .portfolio_service import PortfolioService
from .research.calendar_service import CalendarService
from .research.economic_service import EconomicService
from .research.polymarket import Polymarket
from .research.calendars import OfficialCalendars
from .research.mcp_research import MCPResearch
from .research.research_service import ResearchService
from .research.routes import router as research_router
from .research.store import migrate_research
from .schemas import (
    PortfolioHistory, PortfolioSummary, PortfolioValuation, Position, Side,
    Symbol, Transaction, TransactionInput,
)
from .yahoo import YahooProvider

DEFAULT_DATABASE = Path(__file__).resolve().parents[2] / ".data" / "portfolio.sqlite3"


def database_path(request: Request) -> Path:
    return request.app.state.database


Database = Annotated[Path, Depends(database_path)]


def market_service(request: Request) -> MarketDataService:
    return request.app.state.market


Market = Annotated[MarketDataService, Depends(market_service)]


def _date_range(market: MarketDataService, start: date | None, end: date | None):
    end = end if end is not None else market.today()
    if not FIRST_MARKET_DATE <= end <= market.today():
        raise HTTPException(422, "End date must be between 1970-01-01 and today's US market date.")
    start = start if start is not None else max(FIRST_MARKET_DATE, end - timedelta(days=365))
    if not FIRST_MARKET_DATE <= start <= end <= market.today():
        raise HTTPException(422, "Use dates from 1970-01-01 through today's US market date, with start no later than end.")
    return start, end


def _warm_trade_symbols(
    market: MarketDataService, trades: list[Transaction], incoming: TransactionInput | None,
    previous: Transaction | None = None,
) -> None:
    symbols = {item.symbol for item in (incoming, previous) if item is not None}
    for symbol in sorted(symbols):
        records = [trade for trade in trades if trade.symbol == symbol]
        has_new_sell = incoming is not None and incoming.symbol == symbol and incoming.side == Side.SELL
        if records and (has_new_sell or any(trade.side == Side.SELL for trade in records)):
            first = min(trade.trade_date for trade in records)
            if incoming is not None and incoming.symbol == symbol:
                first = min(first, incoming.trade_date)
            market.get_market_history(symbol, first, market.today())


def create_app(database: Path | None = None, provider: MarketProvider | None = None) -> FastAPI:
    settings = BackgroundSettings.from_env()
    @asynccontextmanager
    async def lifespan(application: FastAPI):
        from .agent.workflow import flush_checkpoint_deletions, lock_workflow_process, open_workflow
        from .research.news_index import NewsIndex

        migrate(application.state.database)
        migrate_research(application.state.research_database)
        application.state.conversations.initialize()
        path = application.state.database.with_name("workflow.sqlite3")
        databases = (application.state.database, application.state.research_database, conversation_path)
        if any(path.resolve() == db.resolve() or (path.exists() and db.exists() and path.samefile(db))
               for db in databases):
            raise ValueError("Workflow checkpoints require a separate database.")
        async with AsyncExitStack() as stack:
            stack.enter_context(lock_workflow_process(path))
            application.state.agent_workflow = await stack.enter_async_context(open_workflow(path))
            application.state.conversations.recover_after_restart()
            await flush_checkpoint_deletions(application.state.agent_workflow, application.state.conversations)
            application.state.news_index = NewsIndex(financial_research, application.state.agent_model)
            scheduler = BackgroundScheduler(application.state.portfolio_service,
                                            application.state.economic_service, settings)
            application.state.background_scheduler = scheduler
            scheduler.start()
            try:
                yield
            finally:
                application.state.agent_workflow = None
                await scheduler.close()
                await financial_research.close()

    application = FastAPI(title="Personal Investment Intelligence Agent", lifespan=lifespan)
    application.state.agent_workflow = None
    application.state.background_scheduler = None
    application.state.database = database or Path(os.getenv("INVESTMENT_DB_PATH", str(DEFAULT_DATABASE)))
    application.state.market = MarketDataService(application.state.database, provider or YahooProvider())
    application.state.portfolio_service = PortfolioService(
        application.state.market, ttl=timedelta(seconds=settings.portfolio_ttl),
    )
    research_default = application.state.database.with_name("research.sqlite3")
    research_database = Path(os.getenv("INVESTMENT_RESEARCH_DB_PATH", str(research_default)))
    if research_database.resolve() == application.state.database.resolve():
        raise ValueError("The research database must be separate from the portfolio database.")
    application.state.research_database = research_database
    conversation_default = application.state.database.with_name("agent.sqlite3")
    conversation_path = Path(os.getenv("INVESTMENT_AGENT_DB_PATH", str(conversation_default)))
    if conversation_path.resolve() in (application.state.database.resolve(), research_database.resolve()):
        raise ValueError("The conversation database must be separate from portfolio and research data.")
    application.state.conversations = ConversationStore(conversation_path)
    application.state.economic_calendar = CalendarService(
        research_database, OfficialCalendars(os.getenv("INVESTMENT_BLS_CONTACT")),
        ttl=timedelta(seconds=settings.calendar_ttl),
    )
    application.state.polymarket = Polymarket()
    application.state.economic_service = EconomicService(
        application.state.economic_calendar, application.state.polymarket,
        ttl=timedelta(seconds=settings.readings_ttl),
    )
    financial_research = ResearchService(
        research_database, MCPResearch(os.getenv("EXA_API_KEY")),
    )
    application.state.financial_research = financial_research
    application.state.agent_model = Ollama(os.getenv("INVESTMENT_OLLAMA_URL", "http://127.0.0.1:11434"))
    application.state.agent_clock = lambda: datetime.now(UTC)
    application.state.agent_runs = {}
    application.state.agent_recent = {}
    application.include_router(research_router)
    application.include_router(agent_router)

    @application.exception_handler(OversellError)
    async def oversell_handler(_request: Request, error: OversellError):
        return JSONResponse(status_code=409, content={"detail": str(error)})

    @application.exception_handler(transactions.TransactionNotFound)
    async def not_found_handler(_request: Request, error: transactions.TransactionNotFound):
        return JSONResponse(status_code=404, content={"detail": str(error)})

    @application.get("/api/transactions")
    def list_trades(path: Database) -> list[Transaction]:
        return transactions.list_transactions(path)

    @application.post("/api/transactions", status_code=status.HTTP_201_CREATED)
    def create_trade(data: TransactionInput, path: Database, market: Market) -> Transaction:
        if data.side == Side.SELL:
            _warm_trade_symbols(market, transactions.list_transactions(path), data)
        return transactions.create_transaction(path, data)

    @application.put("/api/transactions/{transaction_id}")
    def update_trade(transaction_id: int, data: TransactionInput, path: Database, market: Market) -> Transaction:
        trades = transactions.list_transactions(path)
        previous = next((trade for trade in trades if trade.id == transaction_id), None)
        if previous is not None:
            _warm_trade_symbols(market, trades, data, previous)
        return transactions.update_transaction(path, transaction_id, data)

    @application.delete("/api/transactions/{transaction_id}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_trade(transaction_id: int, path: Database, market: Market) -> Response:
        trades = transactions.list_transactions(path)
        previous = next((trade for trade in trades if trade.id == transaction_id), None)
        if previous is not None:
            _warm_trade_symbols(market, trades, None, previous)
        transactions.delete_transaction(path, transaction_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @application.get("/api/portfolio/summary")
    def portfolio_summary(path: Database) -> PortfolioSummary:
        return application.state.portfolio_service.value(transactions.list_transactions(path)).summary

    @application.get("/api/portfolio/positions")
    def portfolio_positions(path: Database) -> list[Position]:
        return application.state.portfolio_service.value(transactions.list_transactions(path)).positions

    @application.get("/api/portfolio/valuation")
    def valuation(
        path: Database, account: str | None = None,
    ) -> PortfolioValuation:
        return application.state.portfolio_service.value(transactions.list_transactions(path, account=account))

    @application.get("/api/portfolio/history")
    def history(
        path: Database, market: Market, start: date | None = None, end: date | None = None,
        account: str | None = None,
    ) -> PortfolioHistory:
        first, last = _date_range(market, start, end)
        return application.state.portfolio_service.history(transactions.list_transactions(path, account=account), first, last)

    @application.get("/api/market/{symbol}/history")
    def price_history(
        symbol: Symbol, market: Market, start: date | None = None, end: date | None = None,
    ) -> MarketHistory:
        first, last = _date_range(market, start, end)
        return market.get_market_history(symbol, first, last)

    @application.post("/api/market/{symbol}/refresh")
    def refresh_prices(
        symbol: Symbol, market: Market, start: date | None = None, end: date | None = None,
    ) -> MarketHistory:
        first, last = _date_range(market, start, end)
        return market.get_market_history(symbol, first, last, force=True)

    return application


app = create_app()
