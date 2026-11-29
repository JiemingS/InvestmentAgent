from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ...research.news_index import NewsIndex
from ...research.economic_service import EconomicService
from ...research.polymarket import Polymarket
from ...schemas import PortfolioHistory
from ..public_search import literal_public_topic, scoped_query
from ..tools import ToolContext, ToolResult


@dataclass(frozen=True)
class Job:
    agent: str
    name: str
    run: Callable[[ToolContext], Awaitable[ToolResult]]
    seconds: float = 30
    search_calls: int = 0
    question: str = ""
    public_query: str | None = None
    parameters: dict | None = None
    dependency: str | None = None
    task_id: str | None = None
    dependencies: tuple[str, ...] = ()


@dataclass
class ResearchContext(ToolContext):
    polymarket: Polymarket | None = None
    news: NewsIndex | None = None
    economic_service: EconomicService | None = None
    inputs: dict = field(default_factory=dict)
    structured: dict = field(default_factory=dict)
    chart: PortfolioHistory | None = field(default=None, init=False)

    def branch(self, question: str) -> "ResearchContext":
        return ResearchContext(self.database, self.market, self.calendar, self.research, question, self.now,
                               polymarket=self.polymarket, news=self.news, portfolio_service=self.portfolio_service,
                               economic_service=self.economic_service)


def public_topic(question: str, proposed: str) -> str | None:
    # Reuse the existing strict query validator. These adapters never use ledger
    # values, previous turns or external pages to construct outgoing queries.
    return scoped_query(question, proposed) or literal_public_topic(question, proposed)
